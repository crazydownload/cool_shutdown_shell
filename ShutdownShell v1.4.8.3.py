#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ShutdownShell v1.4.8.3
Мониторинг сети/дисков + таймер выключения + управление дисплеем.

Исправлено относительно 1.4.8.2:
  * Управление дисплеем больше НЕ выполняется в потоке чтения клавиатуры
    (SendMessageTimeoutW + SMTO_ABORTIFHUNG + отдельный поток).
  * Убран ES_DISPLAY_REQUIRED, из-за которого экран просыпался сразу после гашения.
  * Неблокирующее чтение второго байта расширенных клавиш.
  * Отключён QuickEdit (клик мышью по консоли больше не «вешает» программу).
  * Watchdog потока ввода.
  * Ctrl+F — включить дисплей.
"""

import os
import sys
import json
import time
import re
import threading
import subprocess
import ctypes
import platform

try:
    import winsound
except Exception:
    winsound = None

try:
    import win32api
    import win32con
    _HAS_PYWIN32 = True
except Exception:
    _HAS_PYWIN32 = False

if _HAS_PYWIN32:
    def console_ctrl_handler(ctrl_type):
        if ctrl_type in (
            win32con.CTRL_LOGOFF_EVENT,
            win32con.CTRL_SHUTDOWN_EVENT,
            win32con.CTRL_CLOSE_EVENT
        ):
            print("\n[INFO] Перехвачено событие завершения. Продолжаю работу...\n")
            return True
        return False

    try:
        win32api.SetConsoleCtrlHandler(console_ctrl_handler, True)
    except Exception:
        pass

try:
    import psutil
except Exception:
    psutil = None

try:
    import msvcrt
except Exception:
    msvcrt = None

__version__ = "1.4.8.3"
__author__ = "crazydownload"

if getattr(sys, 'frozen', False):
    APPLICATION_PATH = os.path.dirname(sys.executable)
else:
    APPLICATION_PATH = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(APPLICATION_PATH, "settings.json")

if not os.path.exists(CONFIG_FILE):
    try:
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump({}, f, indent=4, ensure_ascii=False)
        print("Создан новый файл настроек: settings.json")
    except Exception as e:
        print(f"Не удалось создать settings.json: {e}")

# ===========================================================================
#  ПИТАНИЕ / ДИСПЛЕЙ  (WinAPI)
# ===========================================================================
ES_CONTINUOUS       = 0x80000000
ES_SYSTEM_REQUIRED  = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002   # НЕ используем: он запрещает гашение экрана

WM_SYSCOMMAND      = 0x0112
SC_MONITORPOWER    = 0xF170
MONITOR_ON         = -1
MONITOR_STANDBY    = 1
MONITOR_OFF        = 2
HWND_BROADCAST     = 0xFFFF
SMTO_NORMAL        = 0x0000
SMTO_ABORTIFHUNG   = 0x0002
DISPLAY_TIMEOUT_MS = 300

_u32 = None
_k32 = None
wintypes = None

if os.name == 'nt':
    try:
        from ctypes import wintypes

        _u32 = ctypes.WinDLL('user32', use_last_error=True)
        _k32 = ctypes.WinDLL('kernel32', use_last_error=True)

        _u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.DWORD)
        ]
        _u32.SendMessageTimeoutW.restype = wintypes.LPARAM

        _u32.PostMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        _u32.PostMessageW.restype = wintypes.BOOL

        _k32.GetConsoleWindow.argtypes = []
        _k32.GetConsoleWindow.restype = wintypes.HWND

        _k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        _k32.SetThreadExecutionState.restype = wintypes.DWORD
    except Exception:
        _u32 = None
        _k32 = None

_display_lock = threading.Lock()
_console_lock = threading.RLock()


def con_print(text=''):
    """Потокобезопасная печать (чтобы не рвала строку мониторинга)."""
    with _console_lock:
        try:
            print(text, flush=True)
        except Exception:
            pass


def _set_exec_state(flags):
    if os.name != 'nt':
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def restore_power_state():
    """Штатный режим: система не засыпает, экран гасить РАЗРЕШЕНО."""
    _set_exec_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def allow_display_off():
    """Снять все запреты в текущем потоке."""
    _set_exec_state(ES_CONTINUOUS)


def release_power_state():
    """Полностью снять удержания (при выходе из программы)."""
    _set_exec_state(ES_CONTINUOUS)


def _monitor_power_worker(state: int):
    """Выполняется в отдельном потоке: даже зависший WinAPI не тронет ввод."""
    if _u32 is None:
        return
    if not _display_lock.acquire(blocking=False):
        return  # предыдущая операция ещё не завершилась — не плодим потоки
    try:
        res = wintypes.DWORD()
        ok = _u32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, state,
            SMTO_NORMAL | SMTO_ABORTIFHUNG, DISPLAY_TIMEOUT_MS,
            ctypes.byref(res)
        )
        if not ok:
            # Асинхронный fallback — не ждёт ответа окон вообще
            try:
                _u32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, state)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        _display_lock.release()


def _request_monitor_power(state: int) -> bool:
    if os.name != 'nt' or _u32 is None:
        return False
    try:
        threading.Thread(
            target=_monitor_power_worker, args=(state,),
            daemon=True, name='DisplayCtrl'
        ).start()
        return True
    except Exception:
        return False


def turn_off_display(verbose: bool = True) -> bool:
    try:
        allow_display_off()
        ok = _request_monitor_power(MONITOR_OFF)
        if not ok:
            if verbose:
                con_print(f"{Icons.fmt('warning')} Управление дисплеем недоступно")
            return False
        if verbose:
            con_print(f"\n{Icons.fmt('display')} Дисплей выключен")
        return True
    except Exception as e:
        if verbose:
            con_print(f"{Icons.fmt('error')} Ошибка при выключении дисплея: {e}")
        return False


def turn_on_display(verbose: bool = True) -> bool:
    try:
        ok = _request_monitor_power(MONITOR_ON)
        if not ok:
            if verbose:
                con_print(f"{Icons.fmt('warning')} Управление дисплеем недоступно")
            return False
        if verbose:
            con_print(f"{Icons.fmt('success')} Дисплей включён")
        return True
    except Exception as e:
        if verbose:
            con_print(f"{Icons.fmt('error')} Ошибка при включении дисплея: {e}")
        return False


def disable_quick_edit():
    """Клик мышью по консоли не должен блокировать ввод/вывод."""
    if os.name != 'nt':
        return
    try:
        from ctypes import wintypes as wt
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = wt.DWORD()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            ENABLE_EXTENDED_FLAGS = 0x0080
            ENABLE_QUICK_EDIT_MODE = 0x0040
            new_mode = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
            k32.SetConsoleMode(h, new_mode)
    except Exception:
        pass


def flush_input_buffer():
    """Выбросить накопившиеся нажатия (например, после пробуждения экрана)."""
    if msvcrt is None:
        return
    try:
        while msvcrt.kbhit():
            msvcrt.getch()
    except Exception:
        pass


# ===========================================================================
#  ИКОНКИ / ОФОРМЛЕНИЕ
# ===========================================================================
def is_emoji_supported():
    if os.name != 'nt':
        return True
    try:
        release = platform.release()
        if release == '11':
            return True
        return False
    except Exception:
        return False


def clear_console():
    if os.name == 'nt':
        os.system('cls')
    else:
        os.system('clear')


_EMOJI_SUPPORTED = is_emoji_supported()


class Icons:
    EMOJI = {
        'shutdown': '⏻', 'restart': '🔄', 'hibernate': '💤', 'beep': '🔊',
        'network': '📡', 'disk': '💾', 'timer': '⏰', 'delete': '🗑️',
        'edit': '✏️', 'display': '🖥️', 'exit': '🚪', 'question': '❓',
        'error': '❌', 'success': '✅', 'warning': '⚠️', 'info': 'ℹ️',
        'bullet': '🔘', 'download': '📥', 'upload': '📤', 'interface': '📶',
        'partition': '💿', 'profile': '📁', 'save': '💾', 'clock': '⏱️',
        'play': '▶️', 'pause': '⏸️', 'stop': '🛑', 'cancel': '🚨',
        'summary': '📋', 'create': '🆕', 'select': '🚀', 'reorder': '🔄',
        'monitor': '👁️', 'settings': '⚙️', 'user': '👤', 'folder': '📂',
        'list': '📝', 'hourglass': '⏳', 'check': '✓', 'arrow_right': '→',
        'arrow_left': '←', 'up_down': '↕', 'sound': '🔔', 'computer': '🖥️',
        'power': '🔌', 'memory': '🧠', 'chart': '📊', 'key': '🔑',
        'lock': '🔒', 'unlock': '🔓', 'refresh': '🔄', 'search': '🔍',
        'flag': '🚩', 'star': '⭐', 'fire': '🔥', 'gear': '⚙️', 'home': '🏠',
        'back': '🔙', 'next': '🔜', 'fast_forward': '⏩', 'rewind': '⏪',
        'record': '⏺️', 'stopwatch': '⏱️', 'alarm': '⏰', 'bell': '🔔',
        'mute': '🔇', 'volume': '🔈', 'headphones': '🎧', 'microphone': '🎤',
        'camera': '📷', 'video': '📹', 'game': '🎮', 'phone': '📱',
        'email': '📧', 'internet': '🌐', 'cloud': '☁️', 'rain': '🌧️',
        'sun': '☀️', 'moon': '🌙', 'earth': '🌍',
    }

    TEXT = {
        'shutdown': '[X]', 'restart': '[R]', 'hibernate': '[Z]', 'beep': '[BEEP]',
        'network': '[NET]', 'disk': '[DISK]', 'timer': '[TIME]', 'delete': '[DEL]',
        'edit': '[EDIT]', 'display': '[SCR]', 'exit': '[EXIT]', 'question': '[?]',
        'error': '[ERR]', 'success': '[OK]', 'warning': '[!]', 'info': '[i]',
        'bullet': '->', 'download': '[DOWN]', 'upload': '[UP]', 'interface': '[IF]',
        'partition': '[DRV]', 'profile': '[PROF]', 'save': '[SAVE]', 'clock': '[CLK]',
        'play': '[>]', 'pause': '[||]', 'stop': '[STOP]', 'cancel': '[CANCEL]',
        'summary': '[SUM]', 'create': '[NEW]', 'select': '[RUN]', 'reorder': '[ORDER]',
        'monitor': '[MON]', 'settings': '[CFG]', 'user': '[USER]', 'folder': '[DIR]',
        'list': '[LIST]', 'hourglass': '[WAIT]', 'check': '[V]', 'arrow_right': '->',
        'arrow_left': '<-', 'up_down': '|V|', 'sound': '[SND]', 'computer': '[PC]',
        'power': '[PWR]', 'memory': '[MEM]', 'chart': '[CHART]', 'key': '[KEY]',
        'lock': '[LOCK]', 'unlock': '[UNLOCK]', 'refresh': '[REFR]', 'search': '[FIND]',
        'flag': '[FLAG]', 'star': '[*]', 'fire': '[HOT]', 'gear': '[GEAR]', 'home': '[HOME]',
        'back': '[BACK]', 'next': '[NEXT]', 'fast_forward': '[FF]', 'rewind': '[RW]',
        'record': '[REC]', 'stopwatch': '[STPW]', 'alarm': '[ALRM]', 'bell': '[BELL]',
        'mute': '[MUTE]', 'volume': '[VOL]', 'headphones': '[HP]', 'microphone': '[MIC]',
        'camera': '[CAM]', 'video': '[VID]', 'game': '[GAME]', 'phone': '[PHN]',
        'email': '[MAIL]', 'internet': '[WEB]', 'cloud': '[CLD]', 'rain': '[RAIN]',
        'sun': '[SUN]', 'moon': '[MOON]', 'earth': '[EARTH]',
    }

    @classmethod
    def get(cls, name, default=''):
        if _EMOJI_SUPPORTED:
            return cls.EMOJI.get(name, default)
        return cls.TEXT.get(name, default)

    @classmethod
    def fmt(cls, icon_name, text=''):
        if not _EMOJI_SUPPORTED:
            return text
        icon = cls.get(icon_name)
        if icon:
            return f"{icon} {text}"
        return text


def print_header(title):
    if _EMOJI_SUPPORTED:
        print(f"\n╔{'═' * 60}╗")
        print(f"║{title:^60}║")
        print(f"╚{'═' * 60}╝")
    else:
        print(f"\n{'=' * 64}")
        print(f" {title} ".center(64, '='))
        print(f"{'=' * 64}")


def print_subheader(title):
    if _EMOJI_SUPPORTED:
        print(f"\n{'─' * 40}")
        print(title)
        print(f"{'─' * 40}")
    else:
        print(f"\n{'-' * 40}")
        print(title)
        print(f"{'-' * 40}")


def print_section(title):
    if _EMOJI_SUPPORTED:
        print(f"\n{'═' * 60}")
        print(title)
        print(f"{'═' * 60}")
    else:
        print(f"\n{'=' * 60}")
        print(title)
        print(f"{'=' * 60}")


def print_menu_item(number, icon_name, text):
    if not _EMOJI_SUPPORTED:
        print(f"{number}. {text}")
        return
    icon = Icons.get(icon_name)
    if icon:
        print(f"{number}. {icon} {text}")
    else:
        print(f"{number}. {text}")


# ===========================================================================
#  ВРЕМЯ / ДИАЛОГИ
# ===========================================================================
def parse_time_input(time_str: str) -> int:
    if not time_str:
        return 0
    s = re.sub(r"[^0-9hms]", "", time_str.lower())
    h = m = sec = 0
    if 'h' in s:
        parts = s.split('h', 1)
        h = int(parts[0]) if parts[0] else 0
        s = parts[1] if len(parts) > 1 else ''
    if 'm' in s:
        parts = s.split('m', 1)
        m = int(parts[0]) if parts[0] else 0
        s = parts[1] if len(parts) > 1 else ''
    if 's' in s:
        parts = s.split('s', 1)
        sec = int(parts[0]) if parts[0] else 0
    return h * 3600 + m * 60 + sec


def format_time(seconds: int) -> str:
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    parts = []
    if h:
        parts.append(f"{h}h")
    if m or h:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return ' '.join(parts)


def ask_yes_no(question: str, default_yes: bool = False) -> bool:
    default = "1" if default_yes else "2"
    options = "1 - Да / 2 - Нет"
    while True:
        answer = input(f"{question} [{options}] [{default}]: ").strip()
        if not answer:
            answer = default
        if answer == '1':
            return True
        elif answer == '2':
            return False
        else:
            print(f"{Icons.fmt('error')} Неверный ввод. Введите 1 или 2")


def ask_action_mode(question: str, default: str = 's') -> str:
    print(f"\n{question}")
    print_menu_item(1, 'shutdown', "Выключение")
    print_menu_item(2, 'restart', "Перезагрузка")
    print_menu_item(3, 'hibernate', "Спящий режим")
    print_menu_item(4, 'beep', "Звуковой сигнал")
    default_map = {'s': '1', 'r': '2', 'h': '3', 'b': '4'}
    default_num = default_map.get(default, '1')
    while True:
        choice = input(f"Выберите действие (1-4) [{default_num}]: ").strip()
        if not choice:
            choice = default_num
        if choice == '1':
            return 's'
        elif choice == '2':
            return 'r'
        elif choice == '3':
            return 'h'
        elif choice == '4':
            return 'b'
        else:
            print(f"{Icons.fmt('error')} Неверный ввод. Введите число от 1 до 4")


# ===========================================================================
#  ПРОФИЛИ
# ===========================================================================
def load_profiles() -> dict:
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        return {}
    except Exception as e:
        print(f"{Icons.fmt('error')} Ошибка при загрузке профилей: {e}")
        return {}


def save_profiles(profiles: dict) -> bool:
    try:
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(profiles, f, indent=4, ensure_ascii=False)
        return True
    except Exception as e:
        print(f"{Icons.fmt('error')} Ошибка при сохранении профилей: {e}")
        return False


def save_profile(name: str, settings: dict) -> bool:
    profiles = load_profiles()
    profiles[name] = settings
    ok = save_profiles(profiles)
    if ok:
        print(f"{Icons.fmt('success')} Профиль '{name}' сохранён в {CONFIG_FILE}")
    return ok


# ===========================================================================
#  ДЕЙСТВИЯ / ОБРАБОТКА ВВОДА
# ===========================================================================
def perform_action(action_mode: str):
    try:
        if action_mode == 's':
            print(f"{Icons.fmt('shutdown')} Выполняется выключение компьютера...")
            subprocess.run(['shutdown', '/s', '/f', '/t', '0'], capture_output=True, shell=False)
        elif action_mode == 'r':
            print(f"{Icons.fmt('restart')} Выполняется перезагрузка компьютера...")
            subprocess.run(['shutdown', '/r', '/f', '/t', '0'], capture_output=True, shell=False)
        elif action_mode == 'h':
            print(f"{Icons.fmt('hibernate')} Переход в спящий режим...")
            try:
                subprocess.run(['shutdown', '/h'], capture_output=True, shell=False)
            except Exception:
                ctypes.windll.PowrProf.SetSuspendState(0, 1, 0)
        elif action_mode == 'b':
            print(f"{Icons.fmt('beep')} Воспроизведение звукового сигнала...")
            for _ in range(3):
                if winsound is not None:
                    winsound.Beep(1000, 500)
                else:
                    print('\a', end='', flush=True)
                time.sleep(0.3)
    except Exception as e:
        print(f"{Icons.fmt('error')} Ошибка при выполнении действия: {e}")
        try:
            if action_mode == 's':
                os.system("shutdown /s /f /t 0")
            elif action_mode == 'r':
                os.system("shutdown /r /f /t 0")
            elif action_mode == 'h':
                os.system("shutdown /h")
        except Exception:
            pass


def countdown_action(seconds: int, cancel_event: threading.Event, action_mode: str = 's'):
    names = {'s': 'выключение', 'r': 'перезагрузка',
             'h': 'переход в спящий режим', 'b': 'звуковой сигнал'}
    action_name = names.get(action_mode, 'выключение')
    try:
        for i in range(seconds, 0, -1):
            if cancel_event.is_set():
                return
            with _console_lock:
                sys.stdout.write(f"\r{action_name.capitalize()} через {format_time(i)}. [ESC - отмена]".ljust(80))
                sys.stdout.flush()
            time.sleep(1)
        if not cancel_event.is_set():
            print()
            perform_action(action_mode)
    except Exception:
        pass


def check_user_input(cancel_event: threading.Event,
                     monitoring_event: threading.Event = None,
                     pause_event: threading.Event = None):
    """Единственный поток, читающий клавиатуру. Ничего блокирующего внутри быть не должно."""
    if msvcrt is None:
        return
    try:
        while not cancel_event.is_set():
            if msvcrt.kbhit():
                b = msvcrt.getch()

                # Расширенные клавиши: второй байт читаем ТОЛЬКО если он есть
                if b in (b'\x00', b'\xe0'):
                    if msvcrt.kbhit():
                        msvcrt.getch()
                    continue

                if b == b'\x1b':  # ESC
                    cancel_event.set()
                    if monitoring_event:
                        monitoring_event.set()
                    try:
                        subprocess.run(['shutdown', '/a'], capture_output=True, shell=False)
                    except Exception:
                        pass
                    con_print(f"\n{Icons.fmt('cancel')} Действие отменено! Нажмите Enter для возврата в меню...")
                    return

                if b == b'\x13' and monitoring_event is not None and pause_event is not None:  # Ctrl+S
                    if pause_event.is_set():
                        pause_event.clear()
                        con_print(f"\n{Icons.fmt('play')} Мониторинг продолжен (Ctrl+S - пауза)")
                    else:
                        pause_event.set()
                        con_print(f"\n{Icons.fmt('pause')} Мониторинг приостановлен (любая клавиша - продолжить)")
                    continue

                if b == b'\x04':  # Ctrl+D — выключить дисплей (неблокирующе)
                    if turn_off_display(verbose=False):
                        con_print(f"\n{Icons.fmt('display')} Дисплей выключен (мониторинг продолжается). Ctrl+F - включить")
                    else:
                        con_print(f"\n{Icons.fmt('warning')} Не удалось выключить дисплей")
                    continue

                if b == b'\x06':  # Ctrl+F — включить дисплей
                    if turn_on_display(verbose=False):
                        con_print(f"\n{Icons.fmt('success')} Дисплей включён")
                    continue

                if pause_event is not None and pause_event.is_set():
                    pause_event.clear()
                    con_print(f"{Icons.fmt('play')} Мониторинг продолжен (Ctrl+S - пауза)")

            time.sleep(0.08)
    except Exception as e:
        con_print(f"{Icons.fmt('warning')} Ошибка в обработчике ввода: {e}")


def ensure_input_thread(input_thread, cancel_event, monitoring_event=None, pause_event=None):
    """Watchdog: если поток ввода умер — поднимаем заново."""
    if input_thread is not None and input_thread.is_alive():
        return input_thread
    t = threading.Thread(
        target=check_user_input,
        args=(cancel_event, monitoring_event, pause_event),
        daemon=True, name='KeyboardInput'
    )
    t.start()
    return t


# ===========================================================================
#  ДИСКИ
# ===========================================================================
def get_disk_partitions():
    if psutil is None:
        return []
    try:
        partitions = psutil.disk_partitions(all=True)
        return [p.device for p in partitions if p.fstype and 'cdrom' not in p.opts]
    except Exception as e:
        print(f"{Icons.fmt('warning')} Ошибка получения списка дисков: {e}")
        return []


def check_disk_activity_single(disk_letter: str, threshold_mb=1.0, sample_interval=0.5) -> tuple:
    if psutil is None:
        return (False, 0.0)
    try:
        disk_io = psutil.disk_io_counters(perdisk=True)
        if not disk_io:
            return (False, 0.0)

        disk_letter = disk_letter.rstrip(':\\').upper()
        disk_key = None
        for key in disk_io.keys():
            key_normalized = key.upper()
            if ("PHYSICALDRIVE" in key_normalized or
                    key_normalized.startswith(disk_letter) or
                    disk_letter in key_normalized):
                disk_key = key
                break

        if disk_key is None:
            try:
                disk_num = ord(disk_letter) - ord('A')
                for key in disk_io.keys():
                    if f"PHYSICALDRIVE{disk_num}" in key.upper():
                        disk_key = key
                        break
            except Exception:
                pass

        if disk_key is None:
            return check_disk_activity(threshold_mb, sample_interval)

        s1 = disk_io[disk_key]
        time.sleep(sample_interval)
        disk_io2 = psutil.disk_io_counters(perdisk=True)
        if disk_key not in disk_io2:
            return (False, 0.0)
        s2 = disk_io2[disk_key]

        read_diff = s2.read_bytes - s1.read_bytes
        write_diff = s2.write_bytes - s1.write_bytes
        total = read_diff + write_diff
        mb = total / (1024 * 1024) / sample_interval
        return (mb >= threshold_mb, mb)
    except Exception:
        return (False, 0.0)


def check_disk_activity(threshold_mb=1.0, sample_interval=0.5) -> tuple:
    if psutil is None:
        return (False, 0.0)
    try:
        s1 = psutil.disk_io_counters()
        time.sleep(sample_interval)
        s2 = psutil.disk_io_counters()
        total = (s2.read_bytes + s2.write_bytes) - (s1.read_bytes + s1.write_bytes)
        mb = total / (1024 * 1024) / sample_interval
        return (mb >= threshold_mb, mb)
    except Exception:
        return (False, 0.0)


def _create_bar(value, max_speed=100.0, width=10):
    display_value = min(value, max_speed)
    filled = int((display_value / max_speed) * width)
    empty = width - filled
    suffix = "+" if value > max_speed else ""
    if _EMOJI_SUPPORTED:
        return "█" * filled + "░" * empty + suffix
    else:
        return "#" * filled + "-" * empty + suffix


def _format_speed(speed_mb):
    if speed_mb >= 1000:
        return f"{speed_mb / 1000:>5.1f}G"
    else:
        return f"{speed_mb:>6.1f}"


# ===========================================================================
#  МОНИТОРИНГ СЕТИ (+ДИСКИ)
# ===========================================================================
def monitor_traffic(interface: str, traffic_type: str = 'd', allowed_failures=3,
                    threshold=0.5 * 1024 ** 2, interval=5, shutdown_delay=30,
                    action_mode='s', monitor_disk=False, monitor_disk_type='all',
                    monitor_disk_letter=None) -> bool:
    if psutil is None:
        print(f"{Icons.fmt('error')} psutil не установлен — мониторинг невозможен")
        return True

    try:
        counters = psutil.net_io_counters(pernic=True)
        if interface not in counters:
            print(f"{Icons.fmt('error')} Интерфейс '{interface}' не найден.")
            return True

        old = counters[interface]
        old_bytes = old.bytes_sent if traffic_type == 'u' else old.bytes_recv

        old_disk_io = None
        disk_monitor_active = monitor_disk
        if monitor_disk:
            try:
                if monitor_disk_type == 'specific' and monitor_disk_letter:
                    disk_io = psutil.disk_io_counters(perdisk=True)
                    disk_letter_norm = monitor_disk_letter.rstrip(':\\').upper()
                    found = False
                    for key in disk_io.keys():
                        if key.upper().startswith(disk_letter_norm) or disk_letter_norm in key.upper():
                            old_disk_io = disk_io[key]
                            found = True
                            break
                    if not found:
                        old_disk_io = psutil.disk_io_counters()
                        monitor_disk_type = 'all'
                else:
                    old_disk_io = psutil.disk_io_counters()
            except Exception:
                disk_monitor_active = False

        restore_power_state()  # главный поток: экран гасить разрешено

        cancel_event = threading.Event()
        monitoring_event = threading.Event()
        pause_event = threading.Event()

        flush_input_buffer()
        input_thread = ensure_input_thread(None, cancel_event, monitoring_event, pause_event)

        print(f"\n{Icons.fmt('info')} Управление мониторингом:")
        print(f"{Icons.fmt('cancel')} ESC - остановить | Ctrl+S - пауза | Ctrl+D - выкл. дисплей | Ctrl+F - вкл. дисплей")
        if disk_monitor_active:
            disk_label = monitor_disk_letter if monitor_disk_type == 'specific' else "все диски"
            print(f"{Icons.fmt('disk')} Доп. мониторинг: диск {disk_label} (порог 1 МБ/с)")

        fail_count = 0
        DISK_ACTIVITY_THRESHOLD = 1.0
        NET_MAX_BAR = 100.0
        DISK_MAX_BAR = 200.0
        BAR_WIDTH = 10

        while not monitoring_event.is_set():
            try:
                input_thread = ensure_input_thread(input_thread, cancel_event, monitoring_event, pause_event)

                if pause_event.is_set():
                    time.sleep(0.1)
                    continue

                time.sleep(interval)

                new = psutil.net_io_counters(pernic=True)[interface]
                new_bytes = new.bytes_sent if traffic_type == 'u' else new.bytes_recv
                net_speed = (new_bytes - old_bytes) / interval
                net_speed_mb = net_speed / (1024 ** 2)
                direction = "↑UPLOAD" if traffic_type == 'u' else "↓DOWNLOAD"
                old_bytes = new_bytes

                disk_speed_mb = 0.0
                disk_active = False

                if disk_monitor_active and old_disk_io:
                    try:
                        if monitor_disk_type == 'specific' and monitor_disk_letter:
                            new_disk_io = psutil.disk_io_counters(perdisk=True)
                            disk_letter_norm = monitor_disk_letter.rstrip(':\\').upper()
                            new_disk = None
                            for key in new_disk_io.keys():
                                if key.upper().startswith(disk_letter_norm) or disk_letter_norm in key.upper():
                                    new_disk = new_disk_io[key]
                                    break
                            if new_disk:
                                read_diff = new_disk.read_bytes - old_disk_io.read_bytes
                                write_diff = new_disk.write_bytes - old_disk_io.write_bytes
                                total = read_diff + write_diff
                                disk_speed_mb = total / (1024 ** 2) / interval
                                old_disk_io = new_disk
                            else:
                                new_disk_io = psutil.disk_io_counters()
                                read_diff = new_disk_io.read_bytes - old_disk_io.read_bytes
                                write_diff = new_disk_io.write_bytes - old_disk_io.write_bytes
                                total = read_diff + write_diff
                                disk_speed_mb = total / (1024 ** 2) / interval
                                old_disk_io = new_disk_io
                        else:
                            new_disk_io = psutil.disk_io_counters()
                            read_diff = new_disk_io.read_bytes - old_disk_io.read_bytes
                            write_diff = new_disk_io.write_bytes - old_disk_io.write_bytes
                            total = read_diff + write_diff
                            disk_speed_mb = total / (1024 ** 2) / interval
                            old_disk_io = new_disk_io

                        disk_active = disk_speed_mb >= DISK_ACTIVITY_THRESHOLD
                    except Exception:
                        pass

                net_active = net_speed >= threshold
                is_active = net_active or (disk_monitor_active and disk_active)

                net_display = _format_speed(net_speed_mb)
                net_bar = _create_bar(net_speed_mb, max_speed=NET_MAX_BAR, width=BAR_WIDTH)

                if disk_monitor_active:
                    disk_display = _format_speed(disk_speed_mb)
                    disk_bar = _create_bar(disk_speed_mb, max_speed=DISK_MAX_BAR, width=BAR_WIDTH)
                    if not is_active:
                        warn_counter = f"{fail_count + 1}/{allowed_failures}"
                        warn_text = f"⚠ {warn_counter:>5}"
                        output_line = f"\r{direction} {net_display}MB/s{net_bar} | 💾 {disk_display}MB/s{disk_bar} |    {warn_text}"
                    else:
                        output_line = f"\r{direction} {net_display}MB/s{net_bar} | 💾 {disk_display}MB/s{disk_bar} |         "
                else:
                    if not is_active:
                        warn_counter = f"{fail_count + 1}/{allowed_failures}"
                        warn_text = f"⚠ {warn_counter:>5}"
                        output_line = f"\r{direction} {net_display}MB/s{net_bar} |    {warn_text}"
                    else:
                        output_line = f"\r{direction} {net_display}MB/s{net_bar} |         "

                with _console_lock:
                    sys.stdout.write('\r' + ' ' * 90 + '\r')
                    sys.stdout.write(output_line)
                    sys.stdout.flush()

                if is_active:
                    if fail_count > 0:
                        con_print(f"\n{Icons.fmt('success')} Активность восстановлена!")
                    fail_count = 0
                else:
                    fail_count += 1
                    if fail_count >= allowed_failures:
                        con_print(f"\n{Icons.fmt('error')} Критическое падение активности! Инициируется действие...")
                        countdown_action(shutdown_delay, cancel_event, action_mode)
                        if cancel_event.is_set():
                            con_print(f"\n{Icons.fmt('restart')} Перезапуск мониторинга...")
                            return True
                        if action_mode == 'b':
                            con_print(f"\n{Icons.fmt('beep')} Звуковой сигнал выполнен. Возврат в меню...")
                            return True
                        return False

            except (KeyboardInterrupt, SystemExit):
                print(f"\n{Icons.fmt('stop')} Мониторинг остановлен пользователем.")
                return True
            except Exception as e:
                print(f"\n{Icons.fmt('warning')} Ошибка мониторинга: {e}")
                time.sleep(2)
                continue

        print(f"\n{Icons.fmt('stop')} Мониторинг остановлен по запросу пользователя.")
        return True

    except Exception as e:
        print(f"\n{Icons.fmt('error')} Критическая ошибка мониторинга: {e}")
        return True


# ===========================================================================
#  МОНИТОРИНГ ТОЛЬКО ДИСКОВ
# ===========================================================================
def monitor_disk_only(allowed_failures=3, threshold=1.0, interval=5,
                      shutdown_delay=30, action_mode='s', disk_letter=None) -> bool:
    if psutil is None:
        print(f"{Icons.fmt('error')} psutil не установлен — мониторинг невозможен")
        return True

    fail_count = 0
    restore_power_state()

    cancel_event = threading.Event()
    monitoring_event = threading.Event()
    pause_event = threading.Event()

    flush_input_buffer()
    input_thread = ensure_input_thread(None, cancel_event, monitoring_event, pause_event)

    if disk_letter:
        print(f"\n{Icons.fmt('info')} Мониторинг диска: {disk_letter}")
    else:
        print(f"\n{Icons.fmt('info')} Мониторинг всех дисков")
    print(f"{Icons.fmt('cancel')} ESC - остановить | Ctrl+S - пауза | Ctrl+D - выкл. дисплей | Ctrl+F - вкл. дисплей")

    DISK_MAX_BAR = 200.0
    BAR_WIDTH = 30

    while not monitoring_event.is_set():
        try:
            input_thread = ensure_input_thread(input_thread, cancel_event, monitoring_event, pause_event)

            if pause_event.is_set():
                time.sleep(0.1)
                continue

            time.sleep(interval)

            if disk_letter:
                has_activity, disk_speed = check_disk_activity_single(disk_letter, threshold, sample_interval=0.5)
            else:
                has_activity, disk_speed = check_disk_activity(threshold, sample_interval=0.5)

            disk_display = _format_speed(disk_speed)
            disk_bar = _create_bar(disk_speed, max_speed=DISK_MAX_BAR, width=BAR_WIDTH)

            if not has_activity:
                warn_counter = f"{fail_count + 1}/{allowed_failures}"
                warn_text = f"⚠ {warn_counter:>5}"
                output_line = f"\r💾 DISK {disk_display}MB/s{disk_bar} |    {warn_text}"
            else:
                output_line = f"\r💾 DISK {disk_display}MB/s{disk_bar} |         "

            with _console_lock:
                sys.stdout.write('\r' + ' ' * 80 + '\r')
                sys.stdout.write(output_line)
                sys.stdout.flush()

            if has_activity:
                if fail_count > 0:
                    con_print(f"\n{Icons.fmt('success')} Активность восстановлена!")
                fail_count = 0
            else:
                fail_count += 1
                if fail_count >= allowed_failures:
                    con_print(f"\n{Icons.fmt('error')} Критическое падение активности! Инициируется действие...")
                    countdown_action(shutdown_delay, cancel_event, action_mode)
                    if cancel_event.is_set():
                        con_print(f"\n{Icons.fmt('restart')} Перезапуск мониторинга...")
                        return True
                    if action_mode == 'b':
                        con_print(f"\n{Icons.fmt('beep')} Звуковой сигнал выполнен. Возврат в меню...")
                        return True
                    return False

        except (KeyboardInterrupt, SystemExit):
            print(f"\n{Icons.fmt('stop')} Мониторинг остановлен пользователем.")
            return True
        except Exception as e:
            print(f"\n{Icons.fmt('warning')} Ошибка мониторинга: {e}")
            time.sleep(2)
            continue

    print(f"\n{Icons.fmt('stop')} Мониторинг остановлен по запросу пользователя.")
    return True


# ===========================================================================
#  ВЫБОР ДИСКА / ИНТЕРФЕЙСА
# ===========================================================================
def choose_disk():
    if psutil is None:
        print(f"{Icons.fmt('error')} psutil не установлен")
        return False

    partitions = get_disk_partitions()
    if not partitions:
        print(f"{Icons.fmt('error')} Дисковые разделы не найдены")
        return False

    print(f"\n{Icons.fmt('info')} Доступные диски:")
    for i, disk in enumerate(partitions, 1):
        try:
            usage = psutil.disk_usage(disk)
            free_gb = usage.free / (1024 ** 3)
            percent_used = usage.percent
            print(f"{i}. {disk} ({free_gb:.1f}GB свободно, {percent_used:.0f}% использовано)")
        except Exception:
            print(f"{i}. {disk}")
    print(f"{len(partitions) + 1}. Все диски")

    while True:
        choice = input(f"\nВыберите (1-{len(partitions) + 1}) или Enter для отмены: ").strip()
        if not choice:
            return False
        try:
            idx = int(choice) - 1
            if 0 <= idx < len(partitions):
                return partitions[idx].rstrip('\\')
            elif idx == len(partitions):
                return None
            else:
                print(f"{Icons.fmt('error')} Неверный выбор")
        except ValueError:
            print(f"{Icons.fmt('error')} Введите число")


def choose_interface() -> str:
    if psutil is None:
        print(f"{Icons.fmt('error')} psutil не установлен")
        return None
    try:
        nics = list(psutil.net_io_counters(pernic=True).keys())
        if not nics:
            print(f"{Icons.fmt('error')} Интерфейсы не найдены")
            return None

        print_header("ВЫБОР СЕТЕВОГО ИНТЕРФЕЙСА")
        for i, nic in enumerate(nics, 1):
            print(f"{i}. {nic}")

        while True:
            c = input(f"\n{Icons.fmt('bullet')} Выберите (1-{len(nics)}) или Enter для отмены: ")
            if not c:
                return None
            try:
                idx = int(c) - 1
                if 0 <= idx < len(nics):
                    selected = nics[idx]
                    print(f"{Icons.fmt('success')} Выбран: {selected}")
                    return selected
                else:
                    print(f"{Icons.fmt('error')} Неверный номер")
            except Exception:
                print(f"{Icons.fmt('error')} Неверный ввод")
    except Exception as e:
        print(f"{Icons.fmt('error')} Ошибка: {e}")
        return None


# ===========================================================================
#  ТАЙМЕР / УДАЛЕНИЕ / РЕДАКТИРОВАНИЕ / СОЗДАНИЕ
# ===========================================================================
def timed_action_interactive(allow_save: bool = True):
    try:
        print_header("ТАЙМЕР БЫСТРЫЙ СТАРТ")
        action_mode = ask_action_mode("Выберите действие:", 's')

        print_subheader("ВВЕДИТЕ ВРЕМЯ")
        print("Формат: 1h30m15s (ч: h, м: m, с: s)")
        print("Примеры: 30s, 1h30m, 2h, 45m10s")

        while True:
            t_in = input("\nВведите время или Enter для отмены: ").strip()
            if not t_in:
                print("Отмена.")
                return
            secs = parse_time_input(t_in)
            if secs <= 0:
                print(f"{Icons.fmt('error')} Время должно быть больше 0")
                continue
            break

        print(f"\n{Icons.fmt('clock')} Действие через {format_time(secs)}")
        cancel_event = threading.Event()
        flush_input_buffer()
        ensure_input_thread(None, cancel_event)
        countdown_action(secs, cancel_event, action_mode)

        if cancel_event.is_set():
            print(f"\n{Icons.fmt('cancel')} Действие отменено!")
        else:
            print(f"\n{Icons.fmt('success')} Действие выполнено.")

        if allow_save:
            save = ask_yes_no("\nСохранить как профиль?", False)
            if save:
                name = input("Имя профиля: ").strip()
                if name:
                    settings = {'type': 'timer', 'shutdown_delay': secs, 'action_mode': action_mode}
                    save_profile(name, settings)
    except Exception as e:
        print(f"{Icons.fmt('error')} Ошибка: {e}")


def delete_profile():
    clear_console()
    profiles = load_profiles()
    if not profiles:
        print(f"\n{Icons.fmt('warning')} Нет профилей для удаления.")
        return

    print_header("УДАЛЕНИЕ ПРОФИЛЯ")
    names = list(profiles.keys())
    for i, n in enumerate(names, 1):
        print(f"{i}. {n}")

    try:
        choice = input(f"\nНомер для удаления (1-{len(names)}) или 0 для отмены: ").strip()
        if not choice or choice == '0':
            print(f"{Icons.fmt('cancel')} Отмена.")
            return
        idx = int(choice) - 1
        if 0 <= idx < len(names):
            nm = names[idx]
            confirm = ask_yes_no(f"Удалить '{nm}'?", False)
            if confirm:
                del profiles[nm]
                save_profiles(profiles)
                print(f"{Icons.fmt('success')} Удалён.")
            else:
                print(f"{Icons.fmt('cancel')} Отмена.")
        else:
            print(f"{Icons.fmt('error')} Неверный номер.")
    except ValueError:
        print(f"{Icons.fmt('error')} Введите число.")


def edit_profile(profile_name: str) -> bool:
    clear_console()
    profiles = load_profiles()
    if profile_name not in profiles:
        print(f"{Icons.fmt('error')} Профиль не найден.")
        return False

    s = profiles[profile_name]
    new = s.copy()
    changes_log = []

    print_header(f"РЕДАКТИРОВАНИЕ: {profile_name}")
    ptype = s.get('type', 'network' if 'interface' in s else ('disk' if 'disk_threshold' in s else 'timer'))

    def log_change(field_name, old_val, new_val):
        if str(old_val) != str(new_val):
            changes_log.append((field_name, old_val, new_val))
            new[field_name] = new_val
        else:
            new[field_name] = old_val

    # --- Сеть ---
    if ptype == 'network':
        print(f"\n{Icons.fmt('network')} ТИП: Мониторинг сети")
        old_interface = s.get('interface', '')
        print(f"Интерфейс: {old_interface}")
        if ask_yes_no("Сменить интерфейс?", False):
            new_int = choose_interface()
            if new_int:
                log_change("Интерфейс", old_interface, new_int)

        old_traffic = s.get('traffic_type', 'd')
        print(f"\nТип трафика:")
        print_menu_item(1, 'download', "Download")
        print_menu_item(2, 'upload', "Upload")
        default_choice = "1" if old_traffic == 'd' else "2"
        ttype = input(f"Выберите (1/2) [{default_choice}]: ").strip() or default_choice
        val_traffic = 'd' if ttype == '1' else ('u' if ttype == '2' else old_traffic)
        log_change("Трафик", "Download" if old_traffic == 'd' else "Upload",
                   "Download" if val_traffic == 'd' else "Upload")
        new['traffic_type'] = val_traffic

        old_threshold_mb = s.get('threshold', 0.5 * 1024 ** 2) / (1024 ** 2)
        thr = input(f"Порог МБ/с [{old_threshold_mb:.1f}]: ")
        if thr:
            try:
                val_thr = float(thr) * 1024 ** 2
                log_change("Порог сети", f"{old_threshold_mb:.1f} MB/s", f"{float(thr):.1f} MB/s")
                new['threshold'] = val_thr
            except Exception:
                pass

        old_monitor_disk = s.get('monitor_disk', False)
        print(f"\nМониторинг дисков: {'ВКЛ' if old_monitor_disk else 'ВЫКЛ'}")
        if ask_yes_no("Изменить?", False):
            enable = ask_yes_no("Включить?", old_monitor_disk)
            log_change("Мониторинг диска", "ВКЛ" if old_monitor_disk else "ВЫКЛ",
                       "ВКЛ" if enable else "ВЫКЛ")
            new['monitor_disk'] = enable
            if enable:
                print("Тип мониторинга:")
                print_menu_item(1, 'disk', "Все диски")
                print_menu_item(2, 'partition', "Конкретный диск")
                mon_type = input("Выберите (1/2) [1]: ").strip() or '1'
                if mon_type == '2':
                    disk = choose_disk()
                    if disk is not False and disk is not None:
                        log_change("Диск для монит.", s.get('monitor_disk_letter', 'Все'), disk)
                        new['monitor_disk_type'] = 'specific'
                        new['monitor_disk_letter'] = disk
                else:
                    if s.get('monitor_disk_type') != 'all':
                        log_change("Диск для монит.", s.get('monitor_disk_letter', 'Specific'), "Все")
                    new['monitor_disk_type'] = 'all'

    # --- Диски ---
    elif ptype == 'disk':
        print(f"\n{Icons.fmt('disk')} ТИП: Мониторинг дисков")
        old_disk = s.get('disk_letter', 'Все диски')
        print(f"Диск: {old_disk}")
        if ask_yes_no("Сменить диск?", False):
            new_disk = choose_disk()
            if new_disk is not False:
                target = new_disk if new_disk is not None else 'Все диски'
                log_change("Целевой диск", old_disk, target)
                new['disk_letter'] = new_disk

        old_thr = s.get('disk_threshold', 1.0)
        thr = input(f"Порог МБ/с [{old_thr}]: ")
        if thr:
            try:
                log_change("Порог диска", f"{old_thr} MB/s", f"{thr} MB/s")
                new['disk_threshold'] = float(thr)
            except Exception:
                pass

    # --- Таймер ---
    elif ptype == 'timer':
        print(f"\n{Icons.fmt('timer')} ТИП: Таймер")
        old_delay = s.get('shutdown_delay', 30)
        print(f"Задержка: {format_time(old_delay)}")
        delay = input("Новая задержка (Enter - без изменений): ").strip()
        if delay:
            secs = parse_time_input(delay)
            if secs > 0:
                log_change("Задержка", format_time(old_delay), format_time(secs))
                new['shutdown_delay'] = secs

    # --- Общие параметры ---
    if ptype != 'timer':
        old_failures = s.get('allowed_failures', 3)
        af = input(f"Допустимые пропуски [{old_failures}]: ")
        if af:
            try:
                log_change("Пропуски до действия", old_failures, int(af))
                new['allowed_failures'] = int(af)
            except Exception:
                pass

        old_interval = s.get('interval', 5)
        interval = input(f"Интервал (сек) [{old_interval}]: ")
        if interval:
            try:
                log_change("Интервал проверки", f"{old_interval}s", f"{interval}s")
                new['interval'] = int(interval)
            except Exception:
                pass

        old_action = s.get('action_mode', 's')
        print("\nТекущее действие:",
              {'s': 'Выключение', 'r': 'Перезагрузка', 'h': 'Сон', 'b': 'Звук'}.get(old_action, old_action))
        if ask_yes_no("Сменить действие?", False):
            new_action = ask_action_mode("Выберите новое действие:", old_action)
            action_names = {'s': 'Выключение', 'r': 'Перезагрузка', 'h': 'Сон', 'b': 'Звук'}
            log_change("Действие", action_names.get(old_action), action_names.get(new_action))
            new['action_mode'] = new_action

    # --- Сводка ---
    print_section("СВОДКА ИЗМЕНЕНИЙ")
    if not changes_log:
        print(f"{Icons.fmt('info')} Изменений не обнаружено.")
        return False

    print(f"{'Параметр':<20} | {'Было':<20} | {'Стало':<20}")
    print("-" * 66)
    for field, old_v, new_v in changes_log:
        o_str = str(old_v)[:20]
        n_str = str(new_v)[:20]
        print(f"{field:<20} | {o_str:<20} | {n_str:<20}")

    if not ask_yes_no("\nСохранить эти изменения?", True):
        print(f"{Icons.fmt('cancel')} Изменения отменены пользователем.")
        return False

    if save_profile(profile_name, new):
        print(f"{Icons.fmt('success')} Профиль успешно обновлён!")
        return True
    return False


def create_new_profile():
    clear_console()
    print_header("СОЗДАНИЕ ПРОФИЛЯ")

    while True:
        name = input(f"\nИмя профиля: ").strip()
        if not name:
            print(f"{Icons.fmt('error')} Имя не может быть пустым")
            continue
        profiles = load_profiles()
        if name in profiles:
            print(f"{Icons.fmt('error')} Профиль уже существует")
            continue
        break

    print_section("Тип профиля")
    print_menu_item(1, 'network', "Мониторинг сети (+диски)")
    print_menu_item(2, 'disk', "Мониторинг дисков")
    print_menu_item(3, 'timer', "Таймер")
    while True:
        tp = input(f"\nВыберите (1/2/3): ").strip()
        if tp in ('1', '2', '3'):
            break
        print(f"{Icons.fmt('error')} Неверный выбор")

    settings = {}

    if tp == '1':
        print_section("НАСТРОЙКА СЕТИ")
        interface = choose_interface()
        if not interface:
            print(f"{Icons.fmt('cancel')} Отмена.")
            return
        settings['type'] = 'network'
        settings['interface'] = interface

        print_subheader("Тип трафика")
        print_menu_item(1, 'download', "Download (входящий)")
        print_menu_item(2, 'upload', "Upload (исходящий)")
        tt = input("Выберите (1/2) [1]: ").strip() or '1'
        settings['traffic_type'] = 'd' if tt == '1' else 'u'

        thr = input(f"Порог МБ/с [0.5]: ")
        settings['threshold'] = (float(thr) if thr else 0.5) * 1024 ** 2
        af = input(f"Пропуски до действия [3]: ")
        settings['allowed_failures'] = int(af) if af else 3
        interval = input(f"Интервал (сек) [5]: ")
        settings['interval'] = int(interval) if interval else 5
        delay = input(f"Задержка до действия [30s]: ")
        settings['shutdown_delay'] = parse_time_input(delay) if delay else 30
        settings['action_mode'] = ask_action_mode("Действие:", 's')

        print_section("МОНИТОРИНГ ДИСКОВ")
        if ask_yes_no("Включить мониторинг дисков?", False):
            settings['monitor_disk'] = True
            print("Тип:")
            print_menu_item(1, 'disk', "Все диски")
            print_menu_item(2, 'partition', "Конкретный диск")
            mon_type = input("Выберите (1/2) [1]: ").strip() or '1'
            if mon_type == '2':
                disk = choose_disk()
                if disk is False:
                    print(f"{Icons.fmt('cancel')} Отмена.")
                    return
                elif disk is not None:
                    settings['monitor_disk_type'] = 'specific'
                    settings['monitor_disk_letter'] = disk
                else:
                    settings['monitor_disk_type'] = 'all'
            else:
                settings['monitor_disk_type'] = 'all'
        else:
            settings['monitor_disk'] = False

    elif tp == '2':
        settings['type'] = 'disk'
        print_section("НАСТРОЙКА ДИСКОВ")
        disk = choose_disk()
        if disk is False:
            print(f"{Icons.fmt('cancel')} Отмена.")
            return
        if disk is not None:
            settings['disk_letter'] = disk
        thr = input(f"Порог МБ/с [1.0]: ")
        settings['disk_threshold'] = float(thr) if thr else 1.0
        af = input(f"Пропуски [3]: ")
        settings['allowed_failures'] = int(af) if af else 3
        interval = input(f"Интервал (сек) [5]: ")
        settings['interval'] = int(interval) if interval else 5
        delay = input(f"Задержка [30s]: ")
        settings['shutdown_delay'] = parse_time_input(delay) if delay else 30
        settings['action_mode'] = ask_action_mode("Действие:", 's')

    elif tp == '3':
        settings['type'] = 'timer'
        print_section("НАСТРОЙКА ТАЙМЕРА")
        while True:
            delay = input(f"Время задержки: ").strip()
            if not delay:
                print(f"{Icons.fmt('error')} Введите время")
                continue
            sd = parse_time_input(delay)
            if sd <= 0:
                print(f"{Icons.fmt('error')} Время > 0")
                continue
            settings['shutdown_delay'] = sd
            break
        settings['action_mode'] = ask_action_mode("Действие:", 's')

    print_section("СВОДКА")
    print(f"Имя: {name}")
    if save_profile(name, settings):
        print(f"{Icons.fmt('success')} Профиль создан!")
    else:
        print(f"{Icons.fmt('error')} Ошибка сохранения")


# ===========================================================================
#  MAIN
# ===========================================================================
def main():
    try:
        if os.name == 'nt':
            try:
                os.system('chcp 65001 > nul 2>&1')
                ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            except Exception:
                pass
            try:
                sys.stdout.reconfigure(encoding='utf-8')
            except Exception:
                pass
            disable_quick_edit()

        restore_power_state()

        while True:
            clear_console()
            print_header(f"ShutdownShell v{__version__}")
            print(f"\nГЛАВНОЕ МЕНЮ:")
            print_menu_item(1, 'select', "Выбрать существующий профиль (мониторинг / таймер)")
            print_menu_item(2, 'create', "Создать новый профиль")
            print_menu_item(3, 'delete', "Удалить профиль")
            print_menu_item(4, 'edit', "Редактировать профиль")
            print_menu_item(5, 'reorder', "Изменить порядок профилей")
            print_menu_item(6, 'timer', "Таймер быстрый старт (без сохранения)")
            print_menu_item(7, 'disk', "Мониторинг только дисков")
            print_menu_item(8, 'display', "Управление дисплеем")
            print_menu_item(9, 'exit', "Выход")

            ch = input(f"\n{Icons.fmt('bullet')} Выберите (1-9): ")

            if ch == '1':
                profiles = load_profiles()
                if not profiles:
                    print(f"\n{Icons.fmt('warning')} Нет профилей.")
                    continue

                print_header("ВЫБОР ПРОФИЛЯ")
                names = list(profiles.keys())
                for i, n in enumerate(names, 1):
                    ptype = profiles[n].get('type', 'unknown')
                    icon = Icons.get('network' if ptype == 'network' else ('disk' if ptype == 'disk' else 'timer'))
                    print(f"{i}. {icon if icon else ''} {n}")

                sel = input(f"\nНомер (1-{len(names)}) или Enter: ")
                if not sel:
                    continue
                try:
                    idx = int(sel) - 1
                    if idx < 0 or idx >= len(names):
                        print(f"{Icons.fmt('error')} Неверно")
                        continue

                    pname = names[idx]
                    p = profiles[pname]
                    print_header(f"ЗАПУСК: {pname}")

                    if p.get('type') == 'timer':
                        cancel_event = threading.Event()
                        flush_input_buffer()
                        ensure_input_thread(None, cancel_event)
                        countdown_action(p.get('shutdown_delay', 30), cancel_event, p.get('action_mode', 's'))
                        continue

                    if p.get('type') == 'disk':
                        while True:
                            if not monitor_disk_only(
                                p.get('allowed_failures', 3),
                                p.get('disk_threshold', 1.0),
                                p.get('interval', 5),
                                p.get('shutdown_delay', 30),
                                p.get('action_mode', 's'),
                                p.get('disk_letter')
                            ):
                                return
                            print(f"\nEnter - меню, любая клавиша - перезапуск...")
                            flush_input_buffer()
                            if msvcrt and msvcrt.getch() == b'\r':
                                break

                    elif p.get('type') == 'network':
                        while True:
                            if not monitor_traffic(
                                p.get('interface'),
                                p.get('traffic_type', 'd'),
                                p.get('allowed_failures', 3),
                                p.get('threshold', 0.5 * 1024 ** 2),
                                p.get('interval', 5),
                                p.get('shutdown_delay', 30),
                                p.get('action_mode', 's'),
                                p.get('monitor_disk', False),
                                p.get('monitor_disk_type', 'all'),
                                p.get('monitor_disk_letter')
                            ):
                                return
                            print(f"\nEnter - меню, любая клавиша - перезапуск...")
                            flush_input_buffer()
                            if msvcrt and msvcrt.getch() == b'\r':
                                break

                except Exception as e:
                    print(f"{Icons.fmt('error')} Ошибка: {e}")

            elif ch == '2':
                create_new_profile()

            elif ch == '3':
                delete_profile()

            elif ch == '4':
                profiles = load_profiles()
                if not profiles:
                    print(f"\n{Icons.fmt('warning')} Нет профилей.")
                    continue
                print_header("РЕДАКТИРОВАНИЕ")
                names = list(profiles.keys())
                for i, n in enumerate(names, 1):
                    print(f"{i}. {n}")
                sel = input(f"\nНомер (1-{len(names)}) или Enter: ")
                if not sel:
                    continue
                try:
                    idx = int(sel) - 1
                    if 0 <= idx < len(names):
                        edit_profile(names[idx])
                except Exception:
                    print(f"{Icons.fmt('error')} Неверно")

            elif ch == '5':
                profiles = load_profiles()
                if not profiles:
                    print(f"\n{Icons.fmt('warning')} Нет профилей.")
                    continue
                keys = list(profiles.keys())
                print(f"\nТекущий порядок:")
                for i, k in enumerate(keys, 1):
                    print(f"{i}. {k}")
                try:
                    sel = input(f"Номер для перемещения: ")
                    if not sel:
                        continue
                    idx = int(sel) - 1
                    if not (0 <= idx < len(keys)):
                        print(f"{Icons.fmt('error')} Неверно")
                        continue
                    newpos = int(input(f"Новая позиция (1..{len(keys)}): ")) - 1
                    if not (0 <= newpos < len(keys)):
                        print(f"{Icons.fmt('error')} Неверно")
                        continue
                    key = keys.pop(idx)
                    keys.insert(newpos, key)
                    save_profiles({k: profiles[k] for k in keys})
                    print(f"{Icons.fmt('success')} Порядок изменён")
                except Exception:
                    print(f"{Icons.fmt('error')} Ошибка")

            elif ch == '6':
                timed_action_interactive(allow_save=False)

            elif ch == '7':
                try:
                    print_header("МОНИТОРИНГ ДИСКОВ")
                    disk_letter = choose_disk()
                    if disk_letter is False:
                        continue
                    thr = float(input(f"Порог МБ/с [1.0]: ") or 1.0)
                    af = int(input(f"Пропуски [3]: ") or 3)
                    interval = int(input(f"Интервал (сек) [5]: ") or 5)
                    delay = input(f"Задержка [30s]: ")
                    sd = parse_time_input(delay) if delay else 30
                    action = ask_action_mode("Действие:", 's')
                    while True:
                        if not monitor_disk_only(af, thr, interval, sd, action, disk_letter):
                            return
                        print(f"\nEnter - меню, любая клавиша - перезапуск...")
                        flush_input_buffer()
                        if msvcrt and msvcrt.getch() == b'\r':
                            break
                except Exception as e:
                    print(f"{Icons.fmt('error')} Ошибка: {e}")

            elif ch == '8':
                while True:
                    print_header("УПРАВЛЕНИЕ ДИСПЛЕЕМ")
                    print_menu_item(1, 'display', "Выключить")
                    print_menu_item(2, 'display', "Включить")
                    print_menu_item(3, 'display', "Выключить на 5 секунд")
                    print_menu_item(4, 'back', "Назад")
                    c = input(f"\nВыберите: ")
                    if c == '1':
                        turn_off_display()
                    elif c == '2':
                        turn_on_display()
                    elif c == '3':
                        turn_off_display()
                        time.sleep(5)
                        turn_on_display()
                        print(f"{Icons.fmt('success')} Переключён")
                    elif c == '4':
                        break

            elif ch == '9':
                print_header("До свидания!")
                break

            else:
                print(f"{Icons.fmt('error')} Неверный выбор")

    except KeyboardInterrupt:
        print(f"\n{Icons.fmt('stop')} Программа прервана")
    except Exception as e:
        print(f"\n{Icons.fmt('error')} Критическая ошибка: {e}")
    finally:
        release_power_state()


if __name__ == '__main__':
    main()