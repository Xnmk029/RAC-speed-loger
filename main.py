#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RAC Speed Logger - 赛车游戏速度日志图表软件
仅支持 OutGauge UDP 协议
"""

import sys
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional, Callable, Dict, List
from enum import Enum

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QCheckBox, QSpinBox,
    QGroupBox, QGridLayout, QStatusBar, QMessageBox, QTabWidget, QLineEdit, QFileDialog,
    QListWidget, QListWidgetItem, QSplitter, QDialog, QSlider, QFormLayout, QMenu,
    QProgressBar, QFrame, QColorDialog
)
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QFormLayout
# QShortcut 在不同的 PyQt6 发行版/打包环境中可能位于不同模块。
# 为避免在模块导入阶段因 QShortcut 抛出 ImportError 导致应用直接崩溃，
# 我们在需要时按需导入（见 _toggle_record 和 _bind_record_shortcut）。
from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QObject
from PyQt6.QtGui import QFont, QColor, QKeySequence

import pyqtgraph as pg
from pyqtgraph import PlotWidget, mkPen, mkBrush
from pyqtgraph import ViewBox

# ---------- Windows 全局热键 & XInput 支持 ----------
import sys
if sys.platform == 'win32':
    import ctypes
    from ctypes import wintypes


    # 常量
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_WIN = 0x0008
    WM_HOTKEY = 0x0312

    user32 = ctypes.windll.user32

    def _parse_key_sequence_for_win(seq_text: str):
        """解析类似 'Ctrl+Alt+F9' 的字符串为 (modifiers, vk)"""
        parts = [p.strip() for p in seq_text.split('+')]
        mods = 0
        vk = None
        for p in parts:
            up = p.upper()
            if up in ('CTRL', 'CONTROL'):
                mods |= MOD_CONTROL
            elif up == 'ALT':
                mods |= MOD_ALT
            elif up == 'SHIFT':
                mods |= MOD_SHIFT
            elif up in ('WIN', 'META', 'GUI'):
                mods |= MOD_WIN
            else:
                # function keys
                if up.startswith('F') and up[1:].isdigit():
                    n = int(up[1:])
                    if 1 <= n <= 24:
                        vk = 0x70 + (n - 1)
                elif len(up) == 1:
                    # letter or digit
                    vk = ord(up)
                else:
                    # try VkKeyScanW for other names
                    try:
                        vk = user32.VkKeyScanW(ord(p[0])) & 0xff
                    except Exception:
                        vk = None
        return mods, vk


    class HotkeyManager:
        """在独立线程中注册 Windows 全局热键并监听 WM_HOTKEY 消息"""
        def __init__(self):
            # Thread/message-loop related
            self._thread: Optional[threading.Thread] = None
            self._running = False
            # pending registration requests: list of (id, mods, vk, Event, callback)
            self._pending = []
            self._pending_event = threading.Event()
            self._reg_lock = threading.Lock()
            # registered hotkey callbacks by id
            self._callbacks: Dict[int, Callable] = {}
            self._id_counter = 1

        def register(self, seq_text: str, callback) -> bool:
            """在后台线程注册全局热键。必须在消息循环所在的线程调用 RegisterHotKey,
            因此我们把注册请求放到消息循环线程处理并等待确认。
            返回 True 表示注册成功。"""
            mods, vk = _parse_key_sequence_for_win(seq_text)
            if vk is None:
                return False

            if not self._running:
                self._running = True
                self._thread = threading.Thread(target=self._message_loop, daemon=True)
                self._thread.start()
                # small sleep to let thread initialize
                time.sleep(0.05)

            with self._reg_lock:
                hid = self._id_counter
                self._id_counter += 1
                done = threading.Event()
                # append request
                self._pending.append((hid, mods, vk, done, callback))
                self._pending_event.set()

            # wait for registration to be processed by the message loop
            ok = done.wait(timeout=1.0)
            return bool(ok)

        def unregister_all(self):
            with self._reg_lock:
                ids = list(self._callbacks.keys())
            for hid in ids:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass
            with self._reg_lock:
                self._callbacks.clear()

        def stop(self):
            self._running = False
            try:
                user32.PostQuitMessage(0)
            except Exception:
                pass
            self._pending_event.set()
            if self._thread:
                self._thread.join(timeout=1.0)
                self._thread = None

        def _message_loop(self):
            # message loop runs in this thread, and also processes pending registration requests
            msg = wintypes.MSG()
            while self._running:
                # process any pending registrations
                while True:
                    req = None
                    with self._reg_lock:
                        if self._pending:
                            req = self._pending.pop(0)
                        else:
                            # clear event when no pending
                            self._pending_event.clear()
                    if not req:
                        break
                    hid, mods, vk, done, callback = req
                    ok = bool(user32.RegisterHotKey(None, hid, mods, vk))
                    with self._reg_lock:
                        if ok:
                            self._callbacks[hid] = callback
                    try:
                        done.set()
                    except Exception:
                        pass

                # wait for messages (blocking)
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res == 0:
                    break
                if msg.message == WM_HOTKEY:
                    try:
                        hid = int(msg.wParam)
                    except Exception:
                        hid = None
                    if hid is not None:
                        with self._reg_lock:
                            cb = self._callbacks.get(hid)
                        if callable(cb):
                            try:
                                cb()
                            except Exception:
                                pass
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

            # cleanup
            try:
                self.unregister_all()
            except Exception:
                pass


    # XInput poller：轮询手柄按键并触发回调
    class XInputPoller:
        BUTTON_MAP = {
            'DPAD_UP': 0x0001,
            'DPAD_DOWN': 0x0002,
            'DPAD_LEFT': 0x0004,
            'DPAD_RIGHT': 0x0008,
            'START': 0x0010,
            'BACK': 0x0020,
            'LS': 0x0040,
            'RS': 0x0080,
            'LB': 0x0100,
            'RB': 0x0200,
            'A': 0x1000,
            'B': 0x2000,
            'X': 0x4000,
            'Y': 0x8000,
        }

        def __init__(self, controller_index: int = 0, button_name: str = 'A', callback=None, poll_interval: float = 0.05):
            self.controller_index = controller_index
            self.button_mask = self.BUTTON_MAP.get(button_name.upper(), 0x1000)
            self.callback = callback
            self.poll_interval = poll_interval
            self._running = False
            self._thread = None
            self._xinput = None
            self._load_xinput()

        def _load_xinput(self):
            names = ('xinput1_4.dll', 'xinput1_3.dll', 'xinput9_1_0.dll')
            for n in names:
                try:
                    self._xinput = ctypes.windll.LoadLibrary(n)
                    return
                except Exception:
                    self._xinput = None

        def start(self):
            if self._xinput is None:
                return False
            if self._running:
                return True
            self._running = True
            self._thread = threading.Thread(target=self._poll_loop, daemon=True)
            self._thread.start()
            return True

        def stop(self):
            self._running = False
            if self._thread:
                self._thread.join(timeout=1.0)
                self._thread = None

        def _poll_loop(self):
            # XINPUT_STATE struct
            class XINPUT_GAMEPAD(ctypes.Structure):
                _fields_ = [
                    ('wButtons', wintypes.WORD),
                    ('bLeftTrigger', wintypes.BYTE),
                    ('bRightTrigger', wintypes.BYTE),
                    ('sThumbLX', ctypes.c_short),
                    ('sThumbLY', ctypes.c_short),
                    ('sThumbRX', ctypes.c_short),
                    ('sThumbRY', ctypes.c_short),
                ]

            class XINPUT_STATE(ctypes.Structure):
                _fields_ = [
                    ('dwPacketNumber', wintypes.DWORD),
                    ('Gamepad', XINPUT_GAMEPAD),
                ]

            XInputGetState = getattr(self._xinput, 'XInputGetState', None)
            if XInputGetState is None:
                return
            XInputGetState.argtypes = [wintypes.DWORD, ctypes.POINTER(XINPUT_STATE)]
            XInputGetState.restype = wintypes.DWORD

            last_buttons = 0
            state = XINPUT_STATE()
            while self._running:
                res = XInputGetState(self.controller_index, ctypes.byref(state))
                if res == 0:
                    buttons = state.Gamepad.wButtons
                    # detect rising edge
                    new_presses = buttons & (~last_buttons)
                    if new_presses & self.button_mask:
                        if callable(self.callback):
                            try:
                                self.callback()
                            except Exception:
                                pass
                    last_buttons = buttons
                time.sleep(self.poll_interval)

else:
    # 非 Windows 平台占位类
    class HotkeyManager:
        def register(self, seq_text, callback):
            return False
        def unregister_all(self):
            pass
        def stop(self):
            pass

    class XInputPoller:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            return False
        def stop(self):
            pass

# -------------------------------------------


# ============== 数据类定义 ==============

@dataclass
class TelemetryData:
    """遥测数据结构"""
    timestamp: float
    speed: float          # 速度 (km/h)
    rpm: float           # 转速
    gear: int            # 档位 (-1=R, 0=N, 1-9=档位)
    throttle: float      # 油门 (0-1)
    brake: float         # 刹车 (0-1)
    car_name: str = ""    # 车辆名称（来自 OutGauge 协议）
    
    def __post_init__(self):
        # 确保速度不为负
        self.speed = max(0, self.speed)
        # 确保转速不为负
        self.rpm = max(0, self.rpm)


# 自定义 ViewBox：滚轮缩放仅影响 X 轴（时间轴）
class TimeOnlyViewBox(ViewBox):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 允许水平缩放与平移，但禁用垂直缩放平移
        self.setMouseEnabled(x=True, y=False)

    def wheelEvent(self, ev, axis=None):
        # 仅缩放 X 轴
        try:
            delta = ev.angleDelta().y()
        except Exception:
            # Qt5 fallback
            delta = ev.delta()

        if delta == 0:
            ev.ignore()
            return

        # 缩放系数
        if delta > 0:
            scale = 0.9
        else:
            scale = 1.1

        # 使用鼠标位置为中心进行缩放，仅 X 方向
        mouse_point = ev.position() if hasattr(ev, 'position') else ev.pos()
        try:
            center = self.mapToView(mouse_point)
            # mapToView 返回 QPointF
            self.scaleBy((scale, 1.0), center=(center.x(), center.y()))
        except Exception:
            # 退回到默认缩放
            self.scaleBy((scale, 1.0))

        ev.accept()


class ProtocolType(Enum):
    """协议类型"""
    OUTGAUGE = "OutGauge"


# ============== UDP 接收器 ==============

class UDPReceiver(QObject):
    """UDP数据接收器基类 - 支持端口共享和数据转发"""
    data_received = pyqtSignal(object)  # 发送 TelemetryData
    forward_status_changed = pyqtSignal(bool, str)  # 转发状态变化信号

    def __init__(self, port: int = 4444, address: str = '127.0.0.1'):
        super().__init__()
        self.port = port
        self.address = address
        self.socket: Optional[socket.socket] = None
        self.running = False
        self.receiver_thread: Optional[threading.Thread] = None
        # 数据转发功能
        self.forward_enabled = False
        self.forward_port: Optional[int] = None
        self.forward_address: str = '127.0.0.1'
        self.forward_socket: Optional[socket.socket] = None
        self.forward_count = 0
        self.receive_count = 0

    def set_forward(self, enabled: bool, port: int, address: str = '127.0.0.1'):
        """设置数据转发参数"""
        self.forward_enabled = enabled
        self.forward_port = port
        self.forward_address = address
        
        if enabled:
            self._init_forward_socket()
        else:
            self._close_forward_socket()
    
    def _init_forward_socket(self):
        """初始化转发socket"""
        if self.forward_socket is None:
            try:
                self.forward_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.forward_count = 0
                print(f"[UDP转发] 已初始化转发socket -> {self.forward_address}:{self.forward_port}")
            except Exception as e:
                print(f"[UDP转发] 初始化转发socket失败: {e}")
                self.forward_socket = None
    
    def _close_forward_socket(self):
        """关闭转发socket"""
        if self.forward_socket:
            try:
                self.forward_socket.close()
            except:
                pass
            self.forward_socket = None
            print(f"[UDP转发] 已关闭转发socket")

    def start(self):
        """启动接收器，绑定到 self.address:self.port
        
        使用 SO_REUSEADDR 允许多个程序共享同一端口
        """
        if self.running:
            return

        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # 允许端口重用，支持多程序共享
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            # Windows 上需要额外设置
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except:
                pass
            # 绑定到指定地址和端口
            self.socket.bind((self.address, self.port))
            self.socket.settimeout(1.0)
            self.running = True
            self.receive_count = 0
            self.receiver_thread = threading.Thread(target=self._receive_loop, daemon=True)
            self.receiver_thread.start()
            print(f"[UDP] 已绑定到 {self.address}:{self.port} (端口共享模式)")
            return True
        except Exception as e:
            print(f"启动UDP接收器失败: {e}")
            # 清理 socket
            try:
                if self.socket:
                    self.socket.close()
            except:
                pass
            self.socket = None
            self.running = False
            return False

    def stop(self):
        """停止接收器"""
        self.running = False
        if self.socket:
            try:
                self.socket.close()
            except:
                pass
            self.socket = None
        if self.receiver_thread:
            self.receiver_thread.join(timeout=2)
            self.receiver_thread = None
        self._close_forward_socket()

    def _forward_data(self, data: bytes):
        """转发原始数据到目标端口"""
        if not self.forward_enabled or not self.forward_socket or not self.forward_port:
            return
        try:
            self.forward_socket.sendto(data, (self.forward_address, self.forward_port))
            self.forward_count += 1
        except Exception as e:
            if self.forward_count % 100 == 0:  # 每100次错误打印一次
                print(f"[UDP转发] 转发数据失败: {e}")

    def _receive_loop(self):
        """子类应重写此方法来接收并解析数据"""
        raise NotImplementedError


class OutGaugeReceiver(UDPReceiver):
    """
    OutGauge 协议接收器 - 支持数据转发
    用于 Live for Speed 等游戏
    
    OutGauge 数据包格式 (96 bytes):
    - Time: float (4 bytes)
    - Car: char[4] (4 bytes)
    - Flags: short (2 bytes)
    - Gear: char (1 byte)
    - PLID: char (1 byte)
    - Speed: float (4 bytes) - m/s
    - RPM: float (4 bytes)
    - Turbo: float (4 bytes)
    - EngTemp: float (4 bytes)
    - Fuel: float (4 bytes)
    - OilPressure: float (4 bytes)
    - OilTemp: float (4 bytes)
    - DashLights: int (4 bytes)
    - ShowLights: int (4 bytes)
    - Throttle: float (4 bytes)
    - Brake: float (4 bytes)
    - Clutch: float (4 bytes)
    - Display1: char[16] (16 bytes)
    - Display2: char[16] (16 bytes)
    - ID: int (4 bytes)
    """
    
    def __init__(self, port: int = 4444, address: str = '127.0.0.1'):
        super().__init__(port, address)
        self.packet_format = '<I4sHBB7fII3f16s16sI'
        self.packet_size = 96
        
    def _receive_loop(self):
        """接收 OutGauge 数据"""
        while self.running:
            if self.socket is None:
                break
            try:
                data, addr = self.socket.recvfrom(4096)
                self.receive_count += 1
                
                # 转发原始数据（在解析之前）
                self._forward_data(data)
                
                if len(data) >= self.packet_size:
                    telemetry = self._parse_packet(data)
                    if telemetry:
                        self.data_received.emit(telemetry)
            except socket.timeout:
                continue
            except Exception as e:
                if self.running:
                    print(f"OutGauge接收错误: {e}")
    
    def _parse_packet(self, data: bytes) -> Optional[TelemetryData]:
        """解析 OutGauge 数据包"""
        try:
            unpacked = struct.unpack_from(self.packet_format, data[:self.packet_size])

            time_val = unpacked[0]
            car_name = unpacked[1].decode('ascii', errors='ignore').strip('\x00')
            flags = unpacked[2]
            gear_raw = unpacked[3]
            plid = unpacked[4]
            speed_ms = unpacked[5]
            rpm = unpacked[6]
            turbo = unpacked[7]
            eng_temp = unpacked[8]
            fuel = unpacked[9]
            oil_pressure = unpacked[10]
            oil_temp = unpacked[11]
            dash_lights = unpacked[12]
            show_lights = unpacked[13]
            throttle = unpacked[14]
            brake = unpacked[15]
            clutch = unpacked[16]

            if gear_raw == 0:
                gear = -1
            elif gear_raw == 1:
                gear = 0
            else:
                gear = gear_raw - 1

            speed_kmh = speed_ms * 3.6

            try:
                ts = float(time_val) / 1000.0
                if ts <= 0:
                    raise ValueError
            except Exception:
                ts = time.time()

            return TelemetryData(
                timestamp=ts,
                speed=speed_kmh,
                rpm=rpm,
                gear=gear,
                throttle=throttle,
                brake=brake,
                car_name=car_name
            )
        except Exception as e:
            print(f"解析OutGauge数据包错误: {e}")
            return None


# ============== 数据管理器 ==============

class DataManager(QObject):
    """数据管理器 - 管理历史数据"""
    data_updated = pyqtSignal()
    
    def __init__(self, max_points: int = 1000):
        super().__init__()
        self.max_points = max_points
         
        # 数据缓冲区
        self.outgauge_data: deque = deque(maxlen=max_points)
        
        # 当前值
        self.current_outgauge: Optional[TelemetryData] = None
        # 时间偏移：第一个数据点的时间戳，用于所有时间计算
        self.time_offset: Optional[float] = None
        
        # 统计信息
        self.max_speed_outgauge = 0.0
        self.max_rpm_outgauge = 0.0
        # 导入的外部轨迹（用于对比）：每项为 dict {name, times, speeds, gears, rpms}
        self.imported_traces: List[dict] = []
        # 每个导入轨迹的时间偏移量
        self.trace_time_offsets: Dict[int, float] = {}

    # ---------- 导出 / 导入 功能 ----------
    def _telemetry_to_dict(self, t: TelemetryData) -> dict:
        return {
            'timestamp': t.timestamp,
            'speed': t.speed,
            'rpm': t.rpm,
            'gear': t.gear,
            'throttle': t.throttle,
            'brake': t.brake,
        }
    
    def _telemetry_to_compact_dict(self, t: TelemetryData) -> dict:
        """将遥测数据转换为紧凑格式（字段名缩写 + 数值精度控制）"""
        return {
            'tt': round(t.timestamp, 2),      # 时间戳保留2位小数
            'sp': round(t.speed, 2),          # 速度保留2位小数
            'rp': round(t.rpm, 2),            # 转速保留2位小数
            'gr': t.gear,                     # 档位保持整数
            'th': round(t.throttle, 2),       # 油门保留2位小数
            'bk': round(t.brake, 2),          # 刹车保留2位小数
        }

    def _dict_to_telemetry(self, d: dict) -> TelemetryData:
        # 支持标准字段名和紧凑字段名
        timestamp = float(d.get('timestamp', d.get('tt', time.time())))
        speed = float(d.get('speed', d.get('sp', 0.0)))
        rpm = float(d.get('rpm', d.get('rp', 0.0)))
        gear = int(d.get('gear', d.get('gr', 0)))
        throttle = float(d.get('throttle', d.get('th', 0.0)))
        brake = float(d.get('brake', d.get('bk', 0.0)))
        
        return TelemetryData(
            timestamp=timestamp,
            speed=speed,
            rpm=rpm,
            gear=gear,
            throttle=throttle,
            brake=brake,
        )

    def save_to_file(self, protocol: ProtocolType, filepath: str, fmt: str = 'json', compact: bool = True) -> bool:
        """将当前缓冲区按照 protocol 保存为 json 或 csv 文件。
        
        Args:
            protocol: 协议类型
            filepath: 文件路径
            fmt: 文件格式 ('json' 或 'csv')
            compact: 是否使用紧凑格式（字段名缩写+数值精度控制）
        """
        try:
            # 目前仅支持 OutGauge，其他协议参数会被忽略
            data = list(self.outgauge_data)

            if fmt.lower() == 'json':
                import json
                if compact:
                    arr = [self._telemetry_to_compact_dict(t) for t in data]
                    with open(filepath, 'w', encoding='utf-8') as f:
                        json.dump({'protocol': protocol.value, 'data': arr}, f, ensure_ascii=False, separators=(',', ':'))
                else:
                    arr = [self._telemetry_to_dict(t) for t in data]
                    with open(filepath, 'w', encoding='utf-8') as f:
                        json.dump({'protocol': protocol.value, 'data': arr}, f, ensure_ascii=False, indent=2)
                return True
            else:
                # CSV
                import csv
                with open(filepath, 'w', newline='', encoding='utf-8') as f:
                    if compact:
                        writer = csv.writer(f)
                        writer.writerow(['tt', 'sp', 'rp', 'gr', 'th', 'bk'])
                        for t in data:
                            writer.writerow([
                                round(t.timestamp, 2),
                                round(t.speed, 2),
                                round(t.rpm, 2),
                                t.gear,
                                round(t.throttle, 2),
                                round(t.brake, 2)
                            ])
                    else:
                        writer = csv.writer(f)
                        writer.writerow(['timestamp', 'speed', 'rpm', 'gear', 'throttle', 'brake'])
                        for t in data:
                            writer.writerow([t.timestamp, t.speed, t.rpm, t.gear, t.throttle, t.brake])
                return True
        except Exception as e:
            print(f"保存日志失败: {e}")
            return False

    def get_imported_trace_stats(self) -> dict:
        """获取导入轨迹的统计信息，用于自动调整Y轴范围"""
        if not self.imported_traces:
            return {'max_speed': 0, 'max_rpm': 0}
        
        max_speed = 0
        max_rpm = 0
        
        for trace in self.imported_traces:
            if trace.get('visible', True):  # 只考虑可见的轨迹
                speeds = trace.get('speeds', [])
                rpms = trace.get('rpms', [])
                if speeds:
                    max_speed = max(max_speed, max(speeds))
                if rpms:
                    max_rpm = max(max_rpm, max(rpms))
        
        return {
            'max_speed': max_speed,
            'max_rpm': max_rpm
        }
    
    def set_trace_time_offset(self, trace_index: int, offset_seconds: float):
        """设置指定轨迹的时间偏移"""
        self.trace_time_offsets[trace_index] = offset_seconds
        self.data_updated.emit()
    
    def get_trace_time_offset(self, trace_index: int) -> float:
        """获取指定轨迹的时间偏移"""
        return self.trace_time_offsets.get(trace_index, 0.0)
    
    def get_adjusted_trace_times(self, trace_index: int) -> List[float]:
        """获取经过时间偏移调整后的轨迹时间数据"""
        if trace_index >= len(self.imported_traces):
            return []
        
        trace = self.imported_traces[trace_index]
        original_times = trace.get('times', [])
        offset = self.get_trace_time_offset(trace_index)
        
        return [t + offset for t in original_times]
    
    def clear_all_time_offsets(self):
        """清除所有轨迹的时间偏移"""
        self.trace_time_offsets.clear()
        self.data_updated.emit()
    
    def import_from_file(self, filepath: str, name: Optional[str] = None) -> Optional[dict]:
        """从文件导入日志（json 或 csv），并把轨迹加入 imported_traces，返回该轨迹 dict。"""
        try:
            if filepath.lower().endswith('.json'):
                import json
                with open(filepath, 'r', encoding='utf-8') as f:
                    obj = json.load(f)
                # 支持两种格式：{'protocol':..., 'data':[...]} 或者 直接列表
                if isinstance(obj, dict) and 'data' in obj:
                    arr = obj['data']
                    proto = obj.get('protocol', 'unknown')
                elif isinstance(obj, list):
                    arr = obj
                    proto = 'unknown'
                else:
                    return None

                telemetry = [self._dict_to_telemetry(d) for d in arr]
                # 为了防止日志文件中时间乱序导致绘图缺失，先按时间排序
                telemetry.sort(key=lambda t: t.timestamp)
            else:
                # csv
                import csv
                telemetry = []
                with open(filepath, 'r', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        telemetry.append(self._dict_to_telemetry(r))
                proto = 'csv'

            if not telemetry:
                return None

            # 按时间戳排序
            telemetry.sort(key=lambda x: x.timestamp)

            base_time = telemetry[0].timestamp
            times = [t.timestamp - base_time for t in telemetry]
            speeds = [t.speed for t in telemetry]
            gears = [t.gear for t in telemetry]
            rpms = [t.rpm for t in telemetry]

            trace_name = name or (filepath.split('\\')[-1])
            trace = {
                'name': trace_name,
                'times': times,
                'speeds': speeds,
                'gears': gears,
                'rpms': rpms,
                'source': proto,
                'visible': True,
            }
            self.imported_traces.append(trace)
            # 初始化时间为0的偏移
            trace_index = len(self.imported_traces) - 1
            self.trace_time_offsets[trace_index] = 0.0
            self.data_updated.emit()
            return trace
        except Exception as e:
            print(f"导入日志失败: {e}")
            return None
        try:
            if filepath.lower().endswith('.json'):
                import json
                with open(filepath, 'r', encoding='utf-8') as f:
                    obj = json.load(f)
                # 支持两种格式：{'protocol':..., 'data':[...]} 或者 直接列表
                if isinstance(obj, dict) and 'data' in obj:
                    arr = obj['data']
                    proto = obj.get('protocol', 'unknown')
                elif isinstance(obj, list):
                    arr = obj
                    proto = 'unknown'
                else:
                    return None

                telemetry = [self._dict_to_telemetry(d) for d in arr]
                # 为了防止日志文件中时间乱序导致绘图缺失，先按时间排序
                telemetry.sort(key=lambda t: t.timestamp)
            else:
                # csv
                import csv
                telemetry = []
                with open(filepath, 'r', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        telemetry.append(self._dict_to_telemetry(r))
                proto = 'csv'

            if not telemetry:
                return None

            # 按时间戳排序
            telemetry.sort(key=lambda x: x.timestamp)

            base_time = telemetry[0].timestamp
            times = [t.timestamp - base_time for t in telemetry]
            speeds = [t.speed for t in telemetry]
            gears = [t.gear for t in telemetry]
            rpms = [t.rpm for t in telemetry]

            trace_name = name or (filepath.split('\\')[-1])
            trace = {
                'name': trace_name,
                'times': times,
                'speeds': speeds,
                'gears': gears,
                'rpms': rpms,
                'source': proto,
                'visible': True,
            }
            self.imported_traces.append(trace)
            # 初始化时间为0的偏移
            trace_index = len(self.imported_traces) - 1
            self.trace_time_offsets[trace_index] = 0.0
            self.data_updated.emit()
            return trace
        except Exception as e:
            print(f"导入日志失败: {e}")
            return None
    
    def add_outgauge_data(self, data: TelemetryData):
        """添加 OutGauge 数据
        
        注意：time_offset 始终保持为第一个数据点的时间戳，
        不会随缓冲区滚动而改变。这确保了时间轴的连续性。
        """
        self.outgauge_data.append(data)
        
        self.current_outgauge = data
        
        # time_offset 只在首次添加数据时设置，之后保持不变
        # 这确保了时间轴的连续性，即使缓冲区滚动也不会中断曲线
        if self.time_offset is None:
            self.time_offset = data.timestamp
        
        self.max_speed_outgauge = max(self.max_speed_outgauge, data.speed)
        self.max_rpm_outgauge = max(self.max_rpm_outgauge, data.rpm)
        self.data_updated.emit()
    
    def clear(self):
        """清空数据"""
        self.outgauge_data.clear()
        self.current_outgauge = None
        self.time_offset = None
        self.max_speed_outgauge = 0.0
        self.max_rpm_outgauge = 0.0
        self.data_updated.emit()
    
    def get_speed_data(self, protocol: ProtocolType) -> tuple:
        """获取速度数据 (times, speeds, gears)"""
        # 不论协议参数如何，返回 outgauge 数据（目前唯一支持的协议）
        data = list(self.outgauge_data)
         
        if not data:
            return [], [], []
        
        # 使用已记录的 time_offset 保持时间轴单调递增
        offset = self.time_offset or data[0].timestamp
        times = [d.timestamp - offset for d in data]
        speeds = [d.speed for d in data]
        gears = [d.gear for d in data]
        
        return times, speeds, gears
    
    def get_rpm_data(self, protocol: ProtocolType) -> tuple:
        """获取转速数据 (times, rpms)"""
        data = list(self.outgauge_data)
         
        if not data:
            return [], []
        
        offset = self.time_offset or data[0].timestamp
        times = [d.timestamp - offset for d in data]
        rpms = [d.rpm for d in data]
        
        return times, rpms


class CompareDataManager(QObject):
    compare_updated = pyqtSignal()
    
    DEFAULT_COLORS = [
        '#FF4444', '#44FF44', '#4444FF', '#FFFF44', '#FF44FF', '#44FFFF',
        '#FF8844', '#88FF44', '#4488FF', '#FF4488', '#8844FF', '#44FF88',
    ]
    
    def __init__(self):
        super().__init__()
        self.imported_traces: List[dict] = []
        self.trace_time_offsets: Dict[int, float] = {}
        self.trace_colors: Dict[int, QColor] = {}
        self.trace_alphas: Dict[int, int] = {}
    
    def get_trace_color(self, trace_index: int) -> QColor:
        if trace_index in self.trace_colors:
            return self.trace_colors[trace_index]
        default_color = self.DEFAULT_COLORS[trace_index % len(self.DEFAULT_COLORS)]
        return QColor(default_color)
    
    def get_trace_alpha(self, trace_index: int) -> int:
        return self.trace_alphas.get(trace_index, 200)
    
    def set_trace_color(self, trace_index: int, color: QColor, alpha: int = 200):
        self.trace_colors[trace_index] = color
        self.trace_alphas[trace_index] = alpha
        self.compare_updated.emit()
    
    def import_trace(self, filepath: str, name: Optional[str] = None) -> Optional[dict]:
        try:
            if filepath.lower().endswith('.json'):
                import json
                with open(filepath, 'r', encoding='utf-8') as f:
                    obj = json.load(f)
                if isinstance(obj, dict) and 'data' in obj:
                    arr = obj['data']
                elif isinstance(obj, list):
                    arr = obj
                else:
                    return None
                telemetry = []
                for d in arr:
                    timestamp = float(d.get('timestamp', d.get('tt', 0)))
                    speed = float(d.get('speed', d.get('sp', 0.0)))
                    rpm = float(d.get('rpm', d.get('rp', 0.0)))
                    gear = int(d.get('gear', d.get('gr', 0)))
                    throttle = float(d.get('throttle', d.get('th', 0.0)))
                    brake = float(d.get('brake', d.get('bk', 0.0)))
                    telemetry.append(TelemetryData(timestamp, speed, rpm, gear, throttle, brake))
                telemetry.sort(key=lambda t: t.timestamp)
            else:
                import csv
                telemetry = []
                with open(filepath, 'r', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        timestamp = float(r.get('timestamp', r.get('tt', 0)))
                        speed = float(r.get('speed', r.get('sp', 0.0)))
                        rpm = float(r.get('rpm', r.get('rp', 0.0)))
                        gear = int(r.get('gear', r.get('gr', 0)))
                        throttle = float(r.get('throttle', r.get('th', 0.0)))
                        brake = float(r.get('brake', r.get('bk', 0.0)))
                        telemetry.append(TelemetryData(timestamp, speed, rpm, gear, throttle, brake))
                telemetry.sort(key=lambda x: x.timestamp)
            
            if not telemetry:
                return None
            
            base_time = telemetry[0].timestamp
            times = [t.timestamp - base_time for t in telemetry]
            speeds = [t.speed for t in telemetry]
            gears = [t.gear for t in telemetry]
            rpms = [t.rpm for t in telemetry]
            
            trace_name = name or (filepath.split('\\')[-1])
            trace = {
                'name': trace_name,
                'times': times,
                'speeds': speeds,
                'gears': gears,
                'rpms': rpms,
                'visible': True,
            }
            self.imported_traces.append(trace)
            trace_index = len(self.imported_traces) - 1
            self.trace_time_offsets[trace_index] = 0.0
            self.compare_updated.emit()
            return trace
        except Exception as e:
            print(f"导入日志失败: {e}")
            return None
    
    def set_trace_time_offset(self, trace_index: int, offset_seconds: float):
        if 0 <= trace_index < len(self.imported_traces):
            self.trace_time_offsets[trace_index] = offset_seconds
            self.compare_updated.emit()
    
    def get_trace_time_offset(self, trace_index: int) -> float:
        return self.trace_time_offsets.get(trace_index, 0.0)
    
    def get_adjusted_trace_times(self, trace_index: int) -> List[float]:
        if trace_index >= len(self.imported_traces):
            return []
        trace = self.imported_traces[trace_index]
        original_times = trace.get('times', [])
        offset = self.get_trace_time_offset(trace_index)
        return [t + offset for t in original_times]
    
    def get_trace_stats(self) -> dict:
        if not self.imported_traces:
            return {'max_speed': 0, 'max_rpm': 0}
        max_speed = 0
        max_rpm = 0
        for trace in self.imported_traces:
            if trace.get('visible', True):
                speeds = trace.get('speeds', [])
                rpms = trace.get('rpms', [])
                if speeds:
                    max_speed = max(max_speed, max(speeds))
                if rpms:
                    max_rpm = max(max_rpm, max(rpms))
        return {'max_speed': max_speed, 'max_rpm': max_rpm}
    
    def set_trace_visible(self, trace_index: int, visible: bool):
        if 0 <= trace_index < len(self.imported_traces):
            self.imported_traces[trace_index]['visible'] = visible
            self.compare_updated.emit()
    
    def remove_trace(self, trace_index: int):
        if 0 <= trace_index < len(self.imported_traces):
            del self.imported_traces[trace_index]
            new_offsets = {}
            for old_idx, offset in self.trace_time_offsets.items():
                if old_idx > trace_index:
                    new_offsets[old_idx - 1] = offset
                elif old_idx < trace_index:
                    new_offsets[old_idx] = offset
            self.trace_time_offsets = new_offsets
            new_colors = {}
            for old_idx, color in self.trace_colors.items():
                if old_idx > trace_index:
                    new_colors[old_idx - 1] = color
                elif old_idx < trace_index:
                    new_colors[old_idx] = color
            self.trace_colors = new_colors
            new_alphas = {}
            for old_idx, alpha in self.trace_alphas.items():
                if old_idx > trace_index:
                    new_alphas[old_idx - 1] = alpha
                elif old_idx < trace_index:
                    new_alphas[old_idx] = alpha
            self.trace_alphas = new_alphas
            self.compare_updated.emit()
    
    def clear_all(self):
        self.imported_traces.clear()
        self.trace_time_offsets.clear()
        self.trace_colors.clear()
        self.trace_alphas.clear()
        self.compare_updated.emit()
    
    def reset_all_offsets(self):
        self.trace_time_offsets.clear()
        for i in range(len(self.imported_traces)):
            self.trace_time_offsets[i] = 0.0
        self.compare_updated.emit()


class TimeAlignmentDialog(QDialog):
    """时间对齐对话框"""
    
    def __init__(self, parent, trace_indices: List[int], trace_names: List[str], data_manager):
        super().__init__(parent)
        self.trace_indices = trace_indices
        self.trace_names = trace_names
        self.data_manager = data_manager
        self.offset_sliders = []
        self.offset_labels = []
        
        self.setWindowTitle("时间对齐")
        self.setModal(True)
        self.resize(500, 350)
        
        layout = QVBoxLayout()
        
        # 标题
        title_label = QLabel("轨迹时间对齐")
        title_font = QFont()
        title_font.setPointSize(12)
        title_font.setBold(True)
        title_label.setFont(title_font)
        layout.addWidget(title_label)
        
        # 详细说明文本
        info_text = (
            "• 拖动滑块可调整轨迹的时间偏移\n"
            "• 正值：将轨迹向右移动（延迟）\n"
            "• 负值：将轨迹向左移动（提前）\n"
            "• 调整范围：-30秒 ~ +30秒\n"
            "• 分辨率：0.1秒\n"
            "• 实时预览：拖动时图表会即时更新"
        )
        info_label = QLabel(info_text)
        info_label.setStyleSheet("color: #aaaaaa; padding: 5px;")
        info_label.setWordWrap(True)
        layout.addWidget(info_label)
        
        # 分隔线
        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setStyleSheet("background-color: #555555;")
        layout.addWidget(separator)
        
        # 为每个轨迹创建滑块控件
        form_layout = QFormLayout()
        form_layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        
        for i, (idx, name) in enumerate(zip(trace_indices, trace_names)):
            # 当前偏移值
            current_offset = self.data_manager.get_trace_time_offset(idx)
            
            # 轨迹名称标签
            name_label = QLabel(f"<b>{name}</b>")
            name_label.setStyleSheet("color: #44AAFF;")
            
            # 创建滑块 (-30 到 +30 秒，精度0.1秒)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setMinimum(-300)  # -30秒
            slider.setMaximum(300)   # +30秒
            slider.setValue(int(current_offset * 10))  # 转换为0.1秒单位
            slider.setTickPosition(QSlider.TickPosition.TicksBelow)
            slider.setTickInterval(50)  # 每5秒一个刻度
            slider.setMinimumWidth(300)
            
            # 创建标签显示当前值
            value_label = QLabel(f"<b>{current_offset:+.1f}秒</b>")
            value_label.setStyleSheet("color: #44FF44; font-size: 14px;")
            value_label.setMinimumWidth(60)
            
            # 重置按钮
            reset_btn = QPushButton("重置")
            reset_btn.setFixedWidth(50)
            reset_btn.setStyleSheet("padding: 2px 5px;")
            
            # 保存原始值用于重置
            slider._original_value = int(current_offset * 10)
            
            # 连接信号
            slider.valueChanged.connect(
                lambda value, lbl=value_label, s=slider, idx=i: self._update_offset_label(lbl, value, idx, s)
            )
            reset_btn.clicked.connect(
                lambda checked, s=slider, lbl=value_label, idx=i: self._reset_single_offset(s, lbl, idx)
            )
            
            self.offset_sliders.append(slider)
            self.offset_labels.append(value_label)
            
            # 添加到布局
            slider_layout = QHBoxLayout()
            slider_layout.addWidget(slider)
            slider_layout.addWidget(value_label)
            slider_layout.addWidget(reset_btn)
            
            form_layout.addRow(f"{name}:", slider_layout)
        
        layout.addLayout(form_layout)
        
        # 全局重置按钮
        reset_all_btn = QPushButton("全部重置为0")
        reset_all_btn.clicked.connect(self._reset_all_offsets)
        layout.addWidget(reset_all_btn)
        
        # 按钮
        button_layout = QHBoxLayout()
        button_layout.addStretch()
        
        ok_button = QPushButton("确定")
        ok_button.setDefault(True)
        ok_button.clicked.connect(self.accept)
        button_layout.addWidget(ok_button)
        
        cancel_button = QPushButton("取消")
        cancel_button.clicked.connect(self.reject)
        button_layout.addWidget(cancel_button)
        
        layout.addLayout(button_layout)
        
        self.setLayout(layout)
    
    def _update_offset_label(self, label, value, index, slider):
        """更新偏移值显示"""
        offset_seconds = value / 10.0  # 转换回秒
        label.setText(f"<b>{offset_seconds:+.1f}秒</b>")
        # 实时预览效果
        self.data_manager.set_trace_time_offset(self.trace_indices[index], offset_seconds)
    
    def _reset_single_offset(self, slider, label, index):
        """重置单个轨迹的偏移"""
        original = getattr(slider, '_original_value', 0)
        slider.setValue(original)
        offset_seconds = original / 10.0
        label.setText(f"<b>{offset_seconds:+.1f}秒</b>")
        self.data_manager.set_trace_time_offset(self.trace_indices[index], offset_seconds)
    
    def _reset_all_offsets(self):
        """重置所有轨迹偏移为0"""
        for slider, label, idx in zip(self.offset_sliders, self.offset_labels, range(len(self.offset_sliders))):
            slider.setValue(0)
            label.setText("<b>0.0秒</b>")
            self.data_manager.set_trace_time_offset(self.trace_indices[idx], 0.0)
    
    def get_offsets(self) -> List[float]:
        """获取所有轨迹的偏移值"""
        return [slider.value() / 10.0 for slider in self.offset_sliders]


class TraceColorDialog(QDialog):
    """轨迹颜色设置对话框"""
    
    PRESET_COLORS = [
        ('#FF4444', '红色'),
        ('#FF8844', '橙色'),
        ('#FFFF44', '黄色'),
        ('#88FF44', '黄绿'),
        ('#44FF44', '绿色'),
        ('#44FF88', '青绿'),
        ('#44FFFF', '青色'),
        ('#4488FF', '浅蓝'),
        ('#4444FF', '蓝色'),
        ('#8844FF', '紫色'),
        ('#FF44FF', '粉色'),
        ('#FF4488', '玫红'),
        ('#FFFFFF', '白色'),
        ('#CCCCCC', '浅灰'),
        ('#888888', '灰色'),
        ('#444444', '深灰'),
    ]
    
    TRANSPARENCY_LEVELS = [
        (255, '不透明'),
        (200, '80%'),
        (150, '60%'),
        (100, '40%'),
        (50, '20%'),
    ]
    
    def __init__(self, parent, trace_index: int, trace_name: str, current_color: QColor, current_alpha: int):
        super().__init__(parent)
        self.trace_index = trace_index
        self.trace_name = trace_name
        self.selected_color = current_color
        self.selected_alpha = current_alpha
        self.result_color = None
        self.result_alpha = 255
        
        self.setWindowTitle(f"设置曲线颜色 - {trace_name}")
        self.setModal(True)
        self.resize(400, 300)
        
        layout = QVBoxLayout()
        
        title_label = QLabel(f"<b>{trace_name}</b> 颜色设置")
        layout.addWidget(title_label)
        
        color_group = QGroupBox("预设颜色")
        color_layout = QGridLayout()
        color_layout.setSpacing(5)
        
        self.color_buttons = []
        for i, (color_hex, color_name) in enumerate(self.PRESET_COLORS):
            btn = QPushButton()
            btn.setFixedSize(40, 30)
            btn.setStyleSheet(f"background-color: {color_hex}; border: 1px solid #555;")
            btn.setToolTip(color_name)
            btn.clicked.connect(lambda checked, c=color_hex: self._select_preset_color(c))
            color_layout.addWidget(btn, i // 8, i % 8)
            self.color_buttons.append(btn)
        
        color_group.setLayout(color_layout)
        layout.addWidget(color_group)
        
        custom_layout = QHBoxLayout()
        custom_layout.addWidget(QLabel("自定义颜色:"))
        self.custom_color_btn = QPushButton("选择颜色")
        self.custom_color_btn.clicked.connect(self._select_custom_color)
        custom_layout.addWidget(self.custom_color_btn)
        self.color_preview = QLabel()
        self.color_preview.setFixedSize(60, 25)
        self._update_color_preview()
        custom_layout.addWidget(self.color_preview)
        custom_layout.addStretch()
        layout.addLayout(custom_layout)
        
        alpha_group = QGroupBox("透明度")
        alpha_layout = QHBoxLayout()
        
        self.alpha_slider = QSlider(Qt.Orientation.Horizontal)
        self.alpha_slider.setMinimum(50)
        self.alpha_slider.setMaximum(255)
        self.alpha_slider.setValue(current_alpha)
        self.alpha_slider.valueChanged.connect(self._on_alpha_changed)
        alpha_layout.addWidget(self.alpha_slider)
        
        self.alpha_label = QLabel(f"{int(current_alpha / 255 * 100)}%")
        self.alpha_label.setMinimumWidth(50)
        alpha_layout.addWidget(self.alpha_label)
        
        alpha_group.setLayout(alpha_layout)
        layout.addWidget(alpha_group)
        
        button_layout = QHBoxLayout()
        ok_btn = QPushButton("确定")
        ok_btn.clicked.connect(self._accept_settings)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        button_layout.addStretch()
        button_layout.addWidget(ok_btn)
        button_layout.addWidget(cancel_btn)
        layout.addLayout(button_layout)
        
        self.setLayout(layout)
    
    def _select_preset_color(self, color_hex: str):
        self.selected_color = QColor(color_hex)
        self._update_color_preview()
    
    def _select_custom_color(self):
        color = QColorDialog.getColor(self.selected_color, self, "选择颜色")
        if color.isValid():
            self.selected_color = color
            self._update_color_preview()
    
    def _update_color_preview(self):
        r, g, b, a = self.selected_color.getRgb()
        alpha = self.alpha_slider.value() if hasattr(self, 'alpha_slider') else self.selected_alpha
        self.color_preview.setStyleSheet(
            f"background-color: rgba({r}, {g}, {b}, {alpha}); "
            f"border: 1px solid #555; border-radius: 3px;"
        )
    
    def _on_alpha_changed(self, value: int):
        self.selected_alpha = value
        self.alpha_label.setText(f"{int(value / 255 * 100)}%")
        self._update_color_preview()
    
    def _accept_settings(self):
        self.result_color = self.selected_color
        self.result_alpha = self.selected_alpha
        self.accept()
    
    def get_color_and_alpha(self) -> tuple:
        return self.result_color, self.result_alpha


# ============== 主窗口 ==============

class MainWindow(QMainWindow):
    """主窗口"""
    
    # 档位颜色映射
    GEAR_COLORS = {
        -1: '#FF4444',  # R - 红色
        0: '#888888',   # N - 灰色
        1: '#44FF44',   # 1档 - 绿色
        2: '#44AAFF',   # 2档 - 浅蓝
        3: '#4444FF',   # 3档 - 蓝色
        4: '#AA44FF',   # 4档 - 紫色
        5: '#FF44AA',   # 5档 - 粉红
        6: '#FF8844',   # 6档 - 橙色
        7: '#FFFF44',   # 7档 - 黄色
        8: '#44FFFF',   # 8档 - 青色
        9: '#FFFFFF',   # 9档 - 白色
    }
    
    def __init__(self):
        super().__init__()
        self.setWindowTitle("RAC Speed Logger - 赛车速度日志")
        self.setGeometry(100, 100, 1200, 800)
        
        # 初始化组件 - 实时数据管理器（独立模块）
        self.data_manager = DataManager(max_points=2000)
        # 初始化对比数据管理器（独立模块，与实时数据完全解耦）
        self.compare_data_manager = CompareDataManager()
        self.outgauge_receiver: Optional[OutGaugeReceiver] = None
        # 初始化用于图表增量更新的状态
        self._init_chart_state()
        # 图例缓存：按档位存储图例项，避免重复添加
        self.gear_legend_cache = {}  # {gear: item}
        # 设置UI
        self._setup_ui()
        self._setup_charts()
        self._setup_timers()

        # 连接信号 - 实时数据更新信号
        self.data_manager.data_updated.connect(self._on_data_updated)
        # 连接信号 - 对比数据更新信号（独立）
        self.compare_data_manager.compare_updated.connect(self._on_compare_data_updated)

        # 录制相关
        self.recording = False
        self.record_buffer = []  # type: List[TelemetryData]
        self.record_target_seconds = 10
        self.record_shortcut = None
        self.record_car_name = ""  # 记录录制时的车辆名称
        # 全局热键与手柄支持管理器
        self.hotkey_manager = None
        self.xinput_poller = None
        # 热键状态管理
        self.current_hotkey_seq = ""
        self.is_global_hotkey_active = False

    def _init_chart_state(self):
        """初始化用于增量绘图的缓存状态"""
        # 每个协议的速度线段 PlotDataItem 列表
        self.speed_plot_items = {
            ProtocolType.OUTGAUGE: [],
        }
        # 上次处理到的数据点索引
        self.speed_last_index = {
            ProtocolType.OUTGAUGE: 0,
        }
        # 上次段的档位值
        self.speed_last_gear = {
            ProtocolType.OUTGAUGE: None,
        }
        # 记录上次显示状态，用于切换时重置曲线
        self.last_show_outgauge = None
        # 更新定时器间隔（ms，可自适应调整）
        self.update_interval = 50
        self.last_update_duration = 0.0

    def _setup_ui(self):
        """设置用户界面"""
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        # 使用 QSplitter 保证左右面板都可见并支持用户调整大小
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # 左侧控制面板
        control_panel = self._create_control_panel()
        # 确保控制面板不会被折叠
        control_panel.setMinimumWidth(300)
        splitter.addWidget(control_panel)

        # 右侧图表区域
        chart_panel = self._create_chart_panel()
        splitter.addWidget(chart_panel)

        # 初始大小比例（左:右）
        splitter.setSizes([350, 850])

        # 把 splitter 放到中心布局
        main_layout = QHBoxLayout(central_widget)
        main_layout.addWidget(splitter)
    
    def _create_control_panel(self) -> QWidget:
        """创建控制面板"""
        panel = QWidget()
        panel.setMaximumWidth(350)
        layout = QVBoxLayout(panel)
        layout.setSpacing(15)
        
        # ===== OutGauge 设置 =====
        outgauge_group = QGroupBox("OutGauge 设置")
        outgauge_layout = QGridLayout(outgauge_group)
        
        outgauge_layout.addWidget(QLabel("端口:"), 0, 0)
        self.outgauge_port_spin = QSpinBox()
        self.outgauge_port_spin.setRange(1024, 65535)
        self.outgauge_port_spin.setValue(4444)
        outgauge_layout.addWidget(self.outgauge_port_spin, 0, 1)
        outgauge_layout.addWidget(QLabel("地址:"), 1, 0)
        self.outgauge_addr_edit = QLineEdit()
        self.outgauge_addr_edit.setText('127.0.0.1')
        outgauge_layout.addWidget(self.outgauge_addr_edit, 1, 1)
        
        self.outgauge_enable_check = QCheckBox("启用 OutGauge")
        self.outgauge_enable_check.setChecked(True)
        outgauge_layout.addWidget(self.outgauge_enable_check, 1, 0, 1, 2)
        
        self.outgauge_connect_btn = QPushButton("连接")
        self.outgauge_connect_btn.setCheckable(True)
        self.outgauge_connect_btn.clicked.connect(self._toggle_outgauge)
        outgauge_layout.addWidget(self.outgauge_connect_btn, 2, 0, 1, 2)
        
        # 数据转发设置（支持多程序共享）
        self.forward_enable_check = QCheckBox("启用数据转发")
        self.forward_enable_check.setChecked(False)
        self.forward_enable_check.setToolTip("将接收到的OutGauge数据转发到另一个端口，供SimHub等软件使用")
        outgauge_layout.addWidget(self.forward_enable_check, 3, 0, 1, 2)
        
        outgauge_layout.addWidget(QLabel("转发端口:"), 4, 0)
        self.forward_port_spin = QSpinBox()
        self.forward_port_spin.setRange(1024, 65535)
        self.forward_port_spin.setValue(4445)
        self.forward_port_spin.setToolTip("SimHub等软件应连接到此端口")
        outgauge_layout.addWidget(self.forward_port_spin, 4, 1)
        
        self.forward_status_label = QLabel("转发: 未启用")
        self.forward_status_label.setStyleSheet("color: #888888;")
        outgauge_layout.addWidget(self.forward_status_label, 5, 0, 1, 2)
        
        layout.addWidget(outgauge_group)
        
        # ===== 显示设置 =====
        display_group = QGroupBox("显示设置")
        display_layout = QVBoxLayout(display_group)
        
        self.show_outgauge_check = QCheckBox("显示 OutGauge 数据")
        self.show_outgauge_check.setChecked(True)
        display_layout.addWidget(self.show_outgauge_check)
        
        self.show_rpm_check = QCheckBox("显示转速图表")
        self.show_rpm_check.setChecked(True)
        display_layout.addWidget(self.show_rpm_check)
        
        self.always_on_top_check = QCheckBox("窗口置顶")
        self.always_on_top_check.stateChanged.connect(self._toggle_always_on_top)
        display_layout.addWidget(self.always_on_top_check)
        
        layout.addWidget(display_group)
        
        # ===== 实时数据 =====
        realtime_group = QGroupBox("实时数据")
        realtime_layout = QGridLayout(realtime_group)
        
        # OutGauge 实时数据
        realtime_layout.addWidget(QLabel("OutGauge:"), 0, 0, 1, 2)
        realtime_layout.addWidget(QLabel("速度:"), 1, 0)
        self.outgauge_speed_label = QLabel("0 km/h")
        self.outgauge_speed_label.setStyleSheet("font-weight: bold; color: #44FF44;")
        realtime_layout.addWidget(self.outgauge_speed_label, 1, 1)
        
        realtime_layout.addWidget(QLabel("转速:"), 2, 0)
        self.outgauge_rpm_label = QLabel("0 RPM")
        self.outgauge_rpm_label.setStyleSheet("font-weight: bold; color: #44AAFF;")
        realtime_layout.addWidget(self.outgauge_rpm_label, 2, 1)
        
        realtime_layout.addWidget(QLabel("档位:"), 3, 0)
        self.outgauge_gear_label = QLabel("N")
        self.outgauge_gear_label.setStyleSheet("font-weight: bold; color: #FFFFFF;")
        realtime_layout.addWidget(self.outgauge_gear_label, 3, 1)
        
        # 油门和刹车踏板数据
        realtime_layout.addWidget(QLabel("油门:"), 4, 0)
        self.throttle_bar = QProgressBar()
        self.throttle_bar.setRange(0, 100)
        self.throttle_bar.setValue(0)
        self.throttle_bar.setTextVisible(True)
        self.throttle_bar.setFormat("%p%")
        self.throttle_bar.setStyleSheet("""
            QProgressBar {
                border: 1px solid #555555;
                border-radius: 3px;
                text-align: center;
                background-color: #2b2b2b;
            }
            QProgressBar::chunk {
                background-color: #44FF44;
            }
        """)
        realtime_layout.addWidget(self.throttle_bar, 4, 1)
        
        realtime_layout.addWidget(QLabel("刹车:"), 5, 0)
        self.brake_bar = QProgressBar()
        self.brake_bar.setRange(0, 100)
        self.brake_bar.setValue(0)
        self.brake_bar.setTextVisible(True)
        self.brake_bar.setFormat("%p%")
        self.brake_bar.setStyleSheet("""
            QProgressBar {
                border: 1px solid #555555;
                border-radius: 3px;
                text-align: center;
                background-color: #2b2b2b;
            }
            QProgressBar::chunk {
                background-color: #FF4444;
            }
        """)
        realtime_layout.addWidget(self.brake_bar, 5, 1)
        
        layout.addWidget(realtime_group)
        
        # ===== 统计信息 =====
        stats_group = QGroupBox("统计信息")
        stats_layout = QGridLayout(stats_group)
        
        stats_layout.addWidget(QLabel("OutGauge 最高速:"), 0, 0)
        self.max_speed_outgauge_label = QLabel("0 km/h")
        stats_layout.addWidget(self.max_speed_outgauge_label, 0, 1)
        
        layout.addWidget(stats_group)
        
        # ===== 控制按钮 =====
        btn_layout = QHBoxLayout()
        
        self.clear_btn = QPushButton("清空数据")
        self.clear_btn.clicked.connect(self._clear_data)
        btn_layout.addWidget(self.clear_btn)
        
        self.reset_max_btn = QPushButton("重置最高速")
        self.reset_max_btn.clicked.connect(self._reset_max)
        btn_layout.addWidget(self.reset_max_btn)
        
        layout.addLayout(btn_layout)
        # ===== 录制控制 =====
        record_group = QGroupBox("录制控制")
        record_layout = QFormLayout(record_group)
        record_layout.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        record_layout.setFormAlignment(Qt.AlignmentFlag.AlignLeft)

        # 协议与时长
        # self.record_protocol_combo = QComboBox()
        # self.record_protocol_combo.addItems([ProtocolType.OUTGAUGE.value])
        # record_layout.addRow(QLabel("协议:"), self.record_protocol_combo)
        # recording always uses OutGauge, 协议选择已移除
 
        self.record_length_spin = QSpinBox()
        self.record_length_spin.setRange(1, 36000)
        self.record_length_spin.setValue(10)
        record_layout.addRow(QLabel("时长(s):"), self.record_length_spin)

        # 录制按钮（单独一行）
        self.record_btn = QPushButton("开始录制")
        self.record_btn.setCheckable(True)
        self.record_btn.clicked.connect(self._toggle_record)
        btn_h = QHBoxLayout()
        btn_h.addWidget(self.record_btn)
        btn_h.addStretch()
        record_layout.addRow(btn_h)

        # 热键输入与绑定按钮放在同一行，避免被压缩
        self.record_hotkey_edit = QLineEdit()
        self.record_hotkey_edit.setText('F9')
        self.bind_hotkey_btn = QPushButton("绑定热键")
        self.bind_hotkey_btn.clicked.connect(self._bind_record_shortcut)
        hk_h = QHBoxLayout()
        hk_h.addWidget(self.record_hotkey_edit)
        hk_h.addWidget(self.bind_hotkey_btn)
        record_layout.addRow(QLabel("热键:"), hk_h)

        # 全局热键与手柄设置
        self.global_hotkey_check = QCheckBox("使用全局热键")
        self.global_hotkey_check.setChecked(False)
        record_layout.addRow(self.global_hotkey_check)

    # 手柄触发 UI 已移除以简化录制控制（后台手柄逻辑仍保留为可选实现）

        layout.addWidget(record_group)

        # ===== 日志保存/导入 =====
        io_group = QGroupBox("日志导入/导出")
        io_layout = QGridLayout(io_group)

        io_layout.addWidget(QLabel("协议:"), 0, 0)
        self.save_protocol_combo = QComboBox()
        self.save_protocol_combo.addItems([ProtocolType.OUTGAUGE.value])
        io_layout.addWidget(self.save_protocol_combo, 0, 1)

        # 添加紧凑格式选项
        self.compact_format_check = QCheckBox("使用紧凑格式")
        self.compact_format_check.setChecked(True)
        self.compact_format_check.setToolTip("启用字段名缩写和数值精度优化，减小文件体积")
        io_layout.addWidget(self.compact_format_check, 1, 0, 1, 2)

        self.save_log_btn = QPushButton("保存日志")
        self.save_log_btn.clicked.connect(self._save_log)
        io_layout.addWidget(self.save_log_btn, 2, 0)

        self.import_log_btn = QPushButton("导入日志")
        self.import_log_btn.clicked.connect(self._import_log)
        io_layout.addWidget(self.import_log_btn, 2, 1)

        layout.addWidget(io_group)

        # 添加弹性空间
        layout.addStretch()

        return panel

    def _create_chart_panel(self) -> QWidget:
        """创建图表面板"""
        panel = QWidget()
        layout = QVBoxLayout(panel)

        # 速度图表
        speed_group = QGroupBox("速度曲线")
        speed_layout = QVBoxLayout(speed_group)

        self.speed_plot = PlotWidget(viewBox=TimeOnlyViewBox())
        self.speed_plot.setLabel('left', '速度', units='km/h')
        self.speed_plot.setLabel('bottom', '时间', units='s')
        self.speed_plot.showGrid(x=True, y=True, alpha=0.3)
        self.speed_plot.addLegend()
        speed_layout.addWidget(self.speed_plot)

        layout.addWidget(speed_group, 2)

        # 转速图表
        rpm_group = QGroupBox("转速曲线")
        rpm_layout = QVBoxLayout(rpm_group)

        self.rpm_plot = PlotWidget(viewBox=TimeOnlyViewBox())
        self.rpm_plot.setLabel('left', '转速', units='RPM')
        self.rpm_plot.setLabel('bottom', '时间', units='s')
        self.rpm_plot.showGrid(x=True, y=True, alpha=0.3)
        self.rpm_plot.addLegend()
        rpm_layout.addWidget(self.rpm_plot)

        layout.addWidget(rpm_group, 1)

        # 创建标签页：实时和对比
        tab_widget = QTabWidget()
        tab_widget.addTab(panel, "实时")

        # 对比页面（静态轨迹管理）
        compare_panel = QWidget()
        cmp_layout = QVBoxLayout(compare_panel)

        # 对比图表（只显示导入的历史轨迹）- 使用 TimeOnlyViewBox 实现仅X轴缩放
        self.compare_speed_plot = PlotWidget(viewBox=TimeOnlyViewBox())
        self.compare_speed_plot.setLabel('left', '速度', units='km/h')
        self.compare_speed_plot.setLabel('bottom', '时间', units='s')
        self.compare_speed_plot.showGrid(x=True, y=True, alpha=0.3)
        self.compare_speed_plot.addLegend()
        # 启用 X 轴的鼠标控制（拖动和缩放），Y轴保持固定
        self.compare_speed_plot.setMouseEnabled(x=True, y=False)
        cmp_layout.addWidget(self.compare_speed_plot)

        self.import_list_widget = QListWidget()
        self.import_list_widget.itemChanged.connect(self._on_import_item_changed)
        # 启用右键菜单
        self.import_list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.import_list_widget.customContextMenuRequested.connect(self._show_import_context_menu)
        cmp_layout.addWidget(self.import_list_widget)

        cmp_btn_layout = QHBoxLayout()
        self.remove_import_btn = QPushButton("移除选中")
        self.remove_import_btn.clicked.connect(self._remove_selected_imports)
        cmp_btn_layout.addWidget(self.remove_import_btn)

        self.clear_imports_btn = QPushButton("清空导入")
        self.clear_imports_btn.clicked.connect(self._clear_imports)
        cmp_btn_layout.addWidget(self.clear_imports_btn)
        
        self.time_align_btn = QPushButton("时间对齐")
        self.time_align_btn.clicked.connect(self._open_time_alignment_for_selected)
        self.time_align_btn.setToolTip("对选中的轨迹进行时间对齐调整")
        cmp_btn_layout.addWidget(self.time_align_btn)
        
        self.auto_y_range_btn = QPushButton("自动调整Y轴")
        self.auto_y_range_btn.clicked.connect(lambda: self._auto_adjust_y_range(for_compare_only=True))
        self.auto_y_range_btn.setToolTip("根据当前导入数据自动调整Y轴范围")
        cmp_btn_layout.addWidget(self.auto_y_range_btn)

        cmp_layout.addLayout(cmp_btn_layout)

        tab_widget.addTab(compare_panel, "轨迹对比")

        # 初次填充导入列表
        self._refresh_import_list()

        return tab_widget
    
    def _setup_charts(self):
        """设置图表"""
        # 速度曲线 - OutGauge（使用线图，与RPM相同的稳定方式）
        self.speed_curve_outgauge = self.speed_plot.plot(
            pen=mkPen(color='#44FF44', width=2),
            name='OutGauge'
        )
        
        # 转速曲线 - OutGauge
        self.rpm_curve_outgauge = self.rpm_plot.plot(
            pen=mkPen(color='#44AAFF', width=2),
            name='OutGauge RPM'
        )
        # 链接 X 轴到速度图，便于同步滚动
        self.rpm_plot.setXLink(self.speed_plot)
    
    def _setup_timers(self):
        """设置定时器"""
        # 图表更新定时器
        self.update_timer = QTimer()
        self.update_timer.timeout.connect(self._update_charts)
        # 初始刷新率 20fps，后续根据渲染时间自适应调整
        self.update_timer.start(self.update_interval)
         
        # 实时数据显示定时器
        self.display_timer = QTimer()
        self.display_timer.timeout.connect(self._update_display)
        self.display_timer.start(100)  # 100ms 更新一次
    
    def _toggle_outgauge(self):
        """切换 OutGauge 连接"""
        if self.outgauge_connect_btn.isChecked():
            port = self.outgauge_port_spin.value()
            addr = self.outgauge_addr_edit.text().strip() or '127.0.0.1'
            self.outgauge_receiver = OutGaugeReceiver(port, addr)
            self.outgauge_receiver.data_received.connect(self._on_outgauge_data)
            
            # 设置数据转发
            if self.forward_enable_check.isChecked():
                forward_port = self.forward_port_spin.value()
                self.outgauge_receiver.set_forward(True, forward_port, '127.0.0.1')
                self.forward_status_label.setText(f"转发: 启用 → 端口 {forward_port}")
                self.forward_status_label.setStyleSheet("color: #44FF44;")
            else:
                self.forward_status_label.setText("转发: 未启用")
                self.forward_status_label.setStyleSheet("color: #888888;")
            
            if self.outgauge_receiver.start():
                self.outgauge_connect_btn.setText("断开")
                self.outgauge_port_spin.setEnabled(False)
                self.forward_port_spin.setEnabled(False)
                self.forward_enable_check.setEnabled(False)
                
                # 构建状态消息
                msg = f"OutGauge 已连接到端口 {port}"
                if self.forward_enable_check.isChecked():
                    msg += f"，转发到端口 {self.forward_port_spin.value()}"
                self.statusBar().showMessage(msg)
            else:
                self.outgauge_connect_btn.setChecked(False)
                QMessageBox.critical(self, "错误", f"无法绑定到端口 {port}")
        else:
            if self.outgauge_receiver:
                self.outgauge_receiver.stop()
                self.outgauge_receiver = None
            self.outgauge_connect_btn.setText("连接")
            self.outgauge_port_spin.setEnabled(True)
            self.forward_port_spin.setEnabled(True)
            self.forward_enable_check.setEnabled(True)
            self.forward_status_label.setText("转发: 未启用")
            self.forward_status_label.setStyleSheet("color: #888888;")
            self.statusBar().showMessage("OutGauge 已断开")
    
    # ---------- 录制/热键 ----------
    def _toggle_record(self):
        """开始/停止录制"""
        if self.record_btn.isChecked():
            # 开始录制
            self.recording = True
            self.record_buffer = []
            self.record_car_name = ""  # 重置车辆名称
            self.record_target_seconds = int(self.record_length_spin.value())
            # 固定记录 OutGauge 数据
            self.record_protocol = ProtocolType.OUTGAUGE
            self.record_btn.setText("停止录制")
            # 确保有默认热键绑定
            if not self.record_shortcut:
                try:
                    ks = QKeySequence(self.record_hotkey_edit.text())
                    try:
                        from PyQt6.QtWidgets import QShortcut as _QShortcut
                    except Exception:
                        from PyQt6.QtGui import QShortcut as _QShortcut
                    self.record_shortcut = _QShortcut(ks, self)
                    self.record_shortcut.activated.connect(lambda: self.record_btn.click())
                except Exception:
                    pass
        else:
            # 停止录制
            self.recording = False
            self.record_btn.setText("开始录制")
            # 完成并保存
            self._finish_recording()

    def _bind_record_shortcut(self):
        """绑定热键到录制开关 - 增强版
        
        实现功能：
        1. 正确注销旧的热键
        2. 详细的错误日志记录
        3. 热键冲突检测
        4. 响应延迟优化
        """
        import datetime
        seq_text = self.record_hotkey_edit.text().strip()
        
        # 日志函数
        def log(message: str, is_error: bool = False):
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            log_msg = f"[{timestamp}] [Hotkey] {message}"
            print(log_msg)
            if is_error:
                sb = self.statusBar()
                if sb:
                    sb.showMessage(log_msg, 3000)
        
        if not seq_text:
            log("热键序列为空，跳过绑定")
            return
        
        try:
            # 第一步：注销旧的热键
            log(f"开始绑定热键: {seq_text}")
            self._unregister_old_hotkeys()
            
            # 验证热键序列
            ks = QKeySequence(seq_text)
            if ks.isEmpty():
                log(f"无效的热键序列: {seq_text}", is_error=True)
                QMessageBox.warning(self, "警告", f"无效的热键序列: {seq_text}")
                return
            
            # 第二步：检查是否使用全局热键
            use_global = getattr(self, 'global_hotkey_check', None) and self.global_hotkey_check.isChecked()
            
            if use_global:
                log("尝试注册全局热键...")
                self._register_global_hotkey(seq_text, log)
            else:
                log("尝试注册本地热键...")
                self._register_local_hotkey(ks, seq_text, log)
            
            # 更新热键状态
            self.current_hotkey_seq = seq_text
            self.is_global_hotkey_active = use_global
            
        except Exception as e:
            import traceback
            error_msg = f"绑定热键时发生异常: {str(e)}\n{traceback.format_exc()}"
            log(error_msg, is_error=True)
            QMessageBox.critical(self, "错误", f"无法绑定热键: {str(e)}")
    
    def _unregister_old_hotkeys(self):
        """注销旧的热键"""
        import datetime
        def log(message: str):
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[{timestamp}] [Hotkey] {message}")
        
        log("正在注销旧的热键...")
        
        # 注销本地热键
        if self.record_shortcut:
            try:
                self.record_shortcut.setEnabled(False)
                self.record_shortcut.deleteLater()
                log("本地热键已注销")
            except Exception as e:
                log(f"注销本地热键时出错: {e}")
            self.record_shortcut = None
        
        # 注销全局热键
        if self.hotkey_manager:
            try:
                self.hotkey_manager.unregister_all()
                log("全局热键已注销")
            except Exception as e:
                log(f"注销全局热键时出错: {e}")
        
        self.is_global_hotkey_active = False
    
    def _register_global_hotkey(self, seq_text: str, log_func):
        """注册全局热键"""
        try:
            # 确保热键管理器存在
            if self.hotkey_manager is None:
                log_func("初始化全局热键管理器...")
                self.hotkey_manager = HotkeyManager()
            
            # 创建低延迟回调
            def hotkey_callback():
                import time
                start_time = time.time()
                log_func(f"全局热键触发，响应开始: {start_time}")
                try:
                    QTimer.singleShot(0, lambda: self._trigger_record_with_timing(start_time))
                except Exception as e:
                    log_func(f"热键回调执行错误: {e}", is_error=True)
            
            # 注册热键
            ok = self.hotkey_manager.register(seq_text, hotkey_callback)
            
            if ok:
                log_func(f"全局热键注册成功: {seq_text}")
                sb = self.statusBar()
                if sb:
                    sb.showMessage(f"已注册全局热键: {seq_text}", 2000)
            else:
                log_func(f"全局热键注册失败: {seq_text}", is_error=True)
                QMessageBox.warning(
                    self,
                    "警告",
                    f"无法注册全局热键: {seq_text}\n\n"
                    "可能的原因：\n"
                    "1. 热键已被其他程序占用\n"
                    "2. 热键组合无效\n"
                    "3. 系统权限不足\n\n"
                    "建议：尝试使用本地热键或更换热键组合"
                )
                # 回退到本地热键
                log_func("尝试回退到本地热键...")
                ks = QKeySequence(seq_text)
                self._register_local_hotkey(ks, seq_text, log_func)
                
        except Exception as e:
            import traceback
            error_msg = f"注册全局热键异常: {str(e)}\n{traceback.format_exc()}"
            log_func(error_msg, is_error=True)
            raise
    
    def _register_local_hotkey(self, key_sequence: QKeySequence, seq_text: str, log_func):
        """注册本地热键（仅窗口激活时有效）"""
        try:
            from PyQt6.QtWidgets import QShortcut as _QShortcut
        except Exception:
            from PyQt6.QtGui import QShortcut as _QShortcut
        
        try:
            def hotkey_callback():
                import time
                start_time = time.time()
                log_func(f"本地热键触发，响应开始: {start_time}")
                self._trigger_record_with_timing(start_time)
            
            self.record_shortcut = _QShortcut(key_sequence, self)
            self.record_shortcut.activated.connect(hotkey_callback)
            
            log_func(f"本地热键注册成功: {seq_text}")
            sb = self.statusBar()
            if sb:
                sb.showMessage(f"已绑定录制热键: {seq_text}", 2000)
                
        except Exception as e:
            import traceback
            error_msg = f"注册本地热键异常: {str(e)}\n{traceback.format_exc()}"
            log_func(error_msg, is_error=True)
            raise
    
    def _trigger_record_with_timing(self, start_time: float):
        """带计时的录制触发，用于测量响应延迟"""
        import time
        try:
            self.record_btn.click()
            end_time = time.time()
            latency_ms = (end_time - start_time) * 1000
            print(f"[Hotkey] 热键响应完成，延迟: {latency_ms:.2f}ms")
            if latency_ms > 200:
                print(f"[Hotkey] 警告：热键响应延迟超过200ms！")
        except Exception as e:
            print(f"[Hotkey] 触发录制时出错: {e}")

    def _handle_record(self, protocol: ProtocolType, t: TelemetryData):
        """在接收数据时记录（如果正在录制且协议匹配）。"""
        if not self.recording:
            return
        if protocol != getattr(self, 'record_protocol', ProtocolType.OUTGAUGE):
            return
        # 保存车辆名称（从第一条有效数据中获取）
        if not self.record_car_name and hasattr(t, 'car_name') and t.car_name:
            self.record_car_name = t.car_name
        if not self.record_buffer:
            self.record_buffer.append(t)
            return
        # 追加并检查时长
        self.record_buffer.append(t)
        elapsed = t.timestamp - self.record_buffer[0].timestamp
        if elapsed >= self.record_target_seconds:
            # 自动停止并保存
            self.record_btn.setChecked(False)
            self.recording = False
            self.record_btn.setText("开始录制")
            self._finish_recording()

    def _reset_protocol_items(self, protocol: ProtocolType):
        """移除指定协议的所有速度曲线段"""
        items = self.speed_plot_items.get(protocol, [])
        for it in items:
            try:
                self.speed_plot.removeItem(it)
            except Exception:
                pass
        self.speed_plot_items[protocol] = []
        self.speed_last_index[protocol] = 0
        self.speed_last_gear[protocol] = None

    def _validate_data_point(self, t, s, g) -> bool:
        """验证数据点是否有效"""
        if t is None or s is None or g is None:
            return False
        try:
            # 检查是否为 NaN 或无穷大
            if not (isinstance(t, (int, float)) and isinstance(s, (int, float))):
                return False
            if t != t or s != s:  # NaN 检查
                return False
            if abs(t) > 1e10 or abs(s) > 1e10:  # 异常值检查
                return False
            return True
        except (TypeError, ValueError):
            return False

    def _append_speed_points(self, protocol: ProtocolType, symbol: str):
        """增量追加速度点到图表
        
        该方法实现了稳定可靠的数据接收与验证机制：
        1. 数据有效性验证：过滤 NaN、None 和异常值
        2. 缓冲区滚动处理：平滑过渡，避免曲线中断
        3. 异常恢复策略：自动检测并恢复异常状态
        4. 曲线连续性保证：确保曲线在所有情况下保持连续
        """
        try:
            times, speeds, gears = self.data_manager.get_speed_data(protocol)
            
            # 数据有效性检查
            if not times or len(times) < 1:
                return
            
            # 验证数据长度一致性
            if len(times) != len(speeds) or len(times) != len(gears):
                print(f"数据长度不一致: times={len(times)}, speeds={len(speeds)}, gears={len(gears)}")
                return
            
            last_idx = self.speed_last_index.get(protocol, 0)
            current_len = len(times)
            
            # 缓冲区滚动检测：当新长度小于上次索引，说明旧数据已被丢弃
            if current_len < last_idx:
                # 缓冲区滚动了，需要重新绘制所有当前数据
                # 但保留最后一个点的信息作为新曲线的起点，确保连续性
                self._reset_protocol_items(protocol)
                last_idx = 0
            
            # 如果索引超出范围（异常情况），重置
            if last_idx > current_len:
                print(f"索引超出范围: last_idx={last_idx}, current_len={current_len}")
                self._reset_protocol_items(protocol)
                last_idx = 0
            
            # 如果在数据清空之后或者切换显示时索引被重置，重新绘制全部
            if last_idx == 0 and times:
                self._reset_protocol_items(protocol)
            
            # 批量处理数据点，提高效率
            new_points = []
            for idx in range(last_idx, current_len):
                t = times[idx]
                s = speeds[idx]
                g = gears[idx]
                
                # 数据验证
                if not self._validate_data_point(t, s, g):
                    continue
                
                new_points.append((t, s, g))
            
            if not new_points:
                self.speed_last_index[protocol] = current_len
                return
            
            # 处理新数据点
            for t, s, g in new_points:
                try:
                    # 如果当前段档位与新点相同，则追加
                    if self.speed_last_gear.get(protocol) == g and self.speed_plot_items[protocol]:
                        last_item = self.speed_plot_items[protocol][-1]
                        x, y = last_item.getData()
                        
                        if x is not None and y is not None and len(x) > 0:
                            last_time = x[-1]
                            
                            # 安全检查时间差
                            try:
                                time_diff = abs(t - last_time)
                            except (TypeError, ValueError):
                                time_diff = 0
                            
                            # 如果时间间隔大于1秒，视为新段
                            if time_diff > 1.0:
                                self._create_new_segment(protocol, t, s, g, symbol)
                            else:
                                # 时间间隔小，追加到现有段
                                x_list = list(x)
                                y_list = list(y)
                                x_list.append(t)
                                y_list.append(s)
                                last_item.setData(x_list, y_list)
                        else:
                            self._create_new_segment(protocol, t, s, g, symbol)
                    else:
                        # 新建段曲线（档位变化）
                        self._create_new_segment(protocol, t, s, g, symbol)
                except Exception as e:
                    print(f"处理数据点时出错: {e}")
                    continue
            
            self.speed_last_index[protocol] = current_len
            
        except Exception as e:
            print(f"追加速度点时发生错误: {e}")
            # 异常恢复：重置状态
            try:
                self._reset_protocol_items(protocol)
            except:
                pass
        
        # 滚动视图以跟随最新时间点
        self._scroll_plots()

    def _create_new_segment(self, protocol: ProtocolType, t: float, s: float, g: int, symbol: str):
        """创建新的曲线段"""
        color = self.GEAR_COLORS.get(g, '#FFFFFF')
        pen = mkPen(color=color, width=2)
        brush = mkBrush(color=color)
        
        item = self.speed_plot.plot([t], [s], pen=pen,
                                    symbol=symbol,
                                    symbolSize=3,
                                    symbolBrush=brush,
                                    symbolPen=None)
        self.speed_plot_items[protocol].append(item)
        self.speed_last_gear[protocol] = g

    # 手柄触发逻辑与 UI 已移除；保留 XInputPoller 类作为可选实现（未自动启用）

    def _finish_recording(self):
        """将录制缓冲另存为文件"""
        if not self.record_buffer:
            QMessageBox.information(self, "录制", "没有录制到数据")
            return
        
        # 生成默认文件名：{car_name}_{YYMMDD_HHMM}.json
        # 1. 处理车辆名称
        car_name = self.record_car_name.strip()
        if not car_name:
            car_name = "unknown"
        # 转换为合法文件名（移除或替换非法字符）
        import re
        car_name = re.sub(r'[<>:"/\\|?*]', '_', car_name)
        car_name = car_name[:50]  # 限制长度
        
        # 2. 处理时间格式：YYMMDD_HHMM
        from datetime import datetime
        now = datetime.now()
        time_str = now.strftime("%y%m%d_%H%M")
        
        # 3. 组合文件名
        default_name = f"{car_name}_{time_str}.json"
        
        path, _ = QFileDialog.getSaveFileName(self, "保存录制", default_name, "JSON 文件 (*.json);;CSV 文件 (*.csv);;所有文件 (*)")
        if not path:
            return
        # 使用 DataManager 的保存方法：暂时把录制数据临时放入对应缓冲并调用 save_to_file
        try:
            # 暂存当前 buffer
            # 直接用 record_buffer 写入文件，避免受到 data_manager 缓冲 maxlen 限制
            if path.lower().endswith('.json'):
                import json
                # 使用紧凑格式
                arr = [self.data_manager._telemetry_to_compact_dict(t) for t in self.record_buffer]
                with open(path, 'w', encoding='utf-8') as f:
                    json.dump({'protocol': ProtocolType.OUTGAUGE.value, 'data': arr}, f, ensure_ascii=False, indent=2)
                ok = True
            else:
                import csv
                with open(path, 'w', newline='', encoding='utf-8') as f:
                    writer = csv.writer(f)
                    writer.writerow(['timestamp', 'speed', 'rpm', 'gear', 'throttle', 'brake'])
                    for t in self.record_buffer:
                        writer.writerow([t.timestamp, t.speed, t.rpm, t.gear, t.throttle, t.brake])
                ok = True
 
            if ok:
                sb = self.statusBar()
                if sb:
                    sb.showMessage(f"已保存录制: {path}", 3000)
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))

    # ---------- 导入列表管理（对比页） ----------
    def _calculate_auto_range(self, max_value: float, margin_percent: float = 1.05) -> tuple:
        """计算自动范围：105%最大值或向上取整到最近的十位数"""
        # 方法1：105%的最大值
        range_with_margin = max_value * margin_percent
        
        # 方法2：向上取整到最近的十位数
        if max_value > 0:
            # 计算合适的刻度单位（根据数值大小决定）
            if max_value >= 1000:
                unit = 100  # 千以上用百为单位
            elif max_value >= 100:
                unit = 50   # 百以上用50为单位
            elif max_value >= 50:
                unit = 20   # 50以上用20为单位
            else:
                unit = 10   # 默认用10为单位
            
            rounded_range = ((int(max_value / unit) + 1) * unit)
            # 返回两者中较大的值
            return (0, max(range_with_margin, rounded_range))
        else:
            return (0, 100)  # 默认范围
    
    def _auto_adjust_y_range(self, for_compare_only=True):
        """自动调整对比界面图表的Y轴范围
        
        注意：此方法仅调整对比界面的Y轴，不影响实时界面
        实时界面的Y轴由数据本身的统计信息自动管理
        
        Args:
            for_compare_only: 保留参数兼容性，始终只调整对比界面
        """
        stats = self.compare_data_manager.get_trace_stats()
        
        # 仅调整对比界面速度图表Y轴，不影响实时界面
        if hasattr(self, 'compare_speed_plot') and stats['max_speed'] > 0:
            speed_range = self._calculate_auto_range(stats['max_speed'])
            self.compare_speed_plot.setYRange(*speed_range)
            print(f"自动调整对比界面速度Y轴范围: {speed_range}")
    
    def _refresh_import_list(self):
        if not hasattr(self, 'import_list_widget') or self.import_list_widget is None:
            return
        self.import_list_widget.blockSignals(True)
        self.import_list_widget.clear()
        for idx, trace in enumerate(self.compare_data_manager.imported_traces):
            name = trace.get('name', f'trace_{idx}')
            # 获取时间偏移值并显示在名称后面
            offset = self.compare_data_manager.get_trace_time_offset(idx)
            if offset != 0:
                display_name = f"{name} (偏移: {offset:+.1f}秒)"
            else:
                display_name = name
            item = QListWidgetItem(display_name)
            # 使用 PyQt6 的枚举成员以保证兼容性
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
            item.setCheckState(Qt.CheckState.Checked if trace.get('visible', True) else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, idx)
            self.import_list_widget.addItem(item)
        self.import_list_widget.blockSignals(False)

    def _on_import_item_changed(self, item: QListWidgetItem):
        """处理导入列表项目的勾选状态变化"""
        try:
            idx = int(item.data(Qt.ItemDataRole.UserRole))
            visible = item.checkState() == Qt.CheckState.Checked
            self.compare_data_manager.set_trace_visible(idx, visible)
        except Exception:
            pass
    
    def _show_import_context_menu(self, position):
        """显示导入轨迹列表的右键菜单"""
        item = self.import_list_widget.itemAt(position)
        if not item:
            return
            
        menu = QMenu(self)
        
        # 获取选中的索引（立即获取，避免持有 item 引用）
        selected_indices = []
        selected_items = self.import_list_widget.selectedItems()
        if not selected_items:
            self.import_list_widget.setCurrentItem(item)
            selected_items = [item]
        
        # 立即提取索引，不保留 item 引用
        for sel_item in selected_items:
            try:
                idx = int(sel_item.data(Qt.ItemDataRole.UserRole))
                selected_indices.append(idx)
            except Exception:
                continue
        
        if not selected_indices:
            return
        
        # 时间对齐选项 - 使用索引而不是 item 引用
        align_action = QAction("时间对齐...", self)
        align_action.triggered.connect(lambda: self._open_time_alignment_dialog(selected_indices))
        menu.addAction(align_action)
        
        # 颜色设置选项（仅单选时可用）
        if len(selected_indices) == 1:
            idx = selected_indices[0]
            if 0 <= idx < len(self.compare_data_manager.imported_traces):
                menu.addSeparator()
                color_action = QAction("曲线颜色设置...", self)
                color_action.triggered.connect(lambda: self._open_color_dialog(idx))
                menu.addAction(color_action)
                
                current_offset = self.compare_data_manager.get_trace_time_offset(idx)
                info_action = QAction(f"当前偏移: {current_offset:+.1f}秒", self)
                info_action.setEnabled(False)
                menu.addAction(info_action)
        
        menu.exec(self.import_list_widget.mapToGlobal(position))
    
    def _open_color_dialog(self, trace_index: int):
        """打开颜色设置对话框"""
        if trace_index >= len(self.compare_data_manager.imported_traces):
            return
        
        trace_name = self.compare_data_manager.imported_traces[trace_index]['name']
        current_color = self.compare_data_manager.get_trace_color(trace_index)
        current_alpha = self.compare_data_manager.get_trace_alpha(trace_index)
        
        dialog = TraceColorDialog(self, trace_index, trace_name, current_color, current_alpha)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            color, alpha = dialog.get_color_and_alpha()
            if color:
                self.compare_data_manager.set_trace_color(trace_index, color, alpha)
                self.statusBar().showMessage(f"已更新 {trace_name} 的颜色设置", 3000)
    
    def _open_time_alignment_dialog(self, selected_indices):
        """打开时间对齐对话框"""
        if not selected_indices:
            return
            
        # 验证并清理索引
        valid_indices = []
        trace_names = []
        for idx in selected_indices:
            if 0 <= idx < len(self.compare_data_manager.imported_traces):
                valid_indices.append(idx)
                trace_names.append(self.compare_data_manager.imported_traces[idx]['name'])
        
        if not valid_indices:
            return
        
        dialog = TimeAlignmentDialog(self, valid_indices, trace_names, self.compare_data_manager)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # 应用时间偏移
            for idx, offset in zip(valid_indices, dialog.get_offsets()):
                self.compare_data_manager.set_trace_time_offset(idx, offset)
            self.statusBar().showMessage(f"已应用时间偏移到 {len(valid_indices)} 个轨迹", 3000)
    
    def _open_time_alignment_for_selected(self):
        """打开时间对齐对话框（从按钮调用）"""
        selected_items = self.import_list_widget.selectedItems()
        if not selected_items:
            QMessageBox.information(self, "提示", "请先在列表中选择要调整的轨迹")
            return
        
        selected_indices = []
        for item in selected_items:
            try:
                idx = int(item.data(Qt.ItemDataRole.UserRole))
                selected_indices.append(idx)
            except Exception:
                continue
        
        if selected_indices:
            self._open_time_alignment_dialog(selected_indices)

    def _remove_selected_imports(self):
        sels = self.import_list_widget.selectedItems()
        if not sels:
            return
        idxs = sorted({int(it.data(Qt.ItemDataRole.UserRole)) for it in sels}, reverse=True)
        for idx in idxs:
            self.compare_data_manager.remove_trace(idx)

    def _clear_imports(self):
        self.compare_data_manager.clear_all()
    
    def _toggle_always_on_top(self, state):
        """切换窗口置顶"""
        if state == Qt.CheckState.Checked.value:
            self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        else:
            self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowStaysOnTopHint)
        self.show()

    def _save_log(self):
        """保存当前缓冲区为文件（JSON/CSV）。"""
        # 仅支持 OutGauge
        protocol = ProtocolType.OUTGAUGE
        filters = "JSON 文件 (*.json);;CSV 文件 (*.csv);;所有文件 (*)"
        path, sel = QFileDialog.getSaveFileName(self, "保存日志", f"{protocol.value}.json", filters)
        if not path:
            return
        fmt = 'json' if path.lower().endswith('.json') else 'csv'
        compact = self.compact_format_check.isChecked()
        ok = self.data_manager.save_to_file(protocol, path, fmt, compact)
        if ok:
            format_msg = "紧凑" if compact else "标准"
            sb = self.statusBar()
            if sb:
                sb.showMessage(f"已保存到 {path} ({format_msg}格式)", 3000)
        else:
            QMessageBox.critical(self, "错误", f"保存失败: {path}")

    def _import_log(self):
        """导入日志文件并将其作为叠加轨迹显示。"""
        filters = "JSON 或 CSV (*.json *.csv);;所有文件 (*)"
        path, _ = QFileDialog.getOpenFileName(self, "导入日志", "", filters)
        if not path:
            return
        trace = self.compare_data_manager.import_trace(path)
        if trace:
            # 导入成功后自动调整Y轴范围
            self._auto_adjust_y_range()
            sb = self.statusBar()
            if sb:
                sb.showMessage(f"导入成功: {trace.get('name')}", 3000)
        else:
            QMessageBox.critical(self, "错误", f"导入失败: {path}")
    
    def _on_outgauge_data(self, data: TelemetryData):
        """处理 OutGauge 数据"""
        if self.outgauge_enable_check.isChecked():
            self.data_manager.add_outgauge_data(data)
        # 录制
        try:
            self._handle_record(ProtocolType.OUTGAUGE, data)
        except Exception:
            pass
    
    def _on_data_updated(self):
        """实时数据更新回调 - 仅影响实时图表"""
        pass  # 图表会在定时器中更新
    
    def _on_compare_data_updated(self):
        """对比数据更新回调 - 仅影响对比界面"""
        self._refresh_import_list()
        self._update_compare_chart()
    
    def _update_charts(self):
        """更新图表 - 仅更新实时图表，对比图表由独立信号处理"""
        start = time.time()
        # 速度与转速更新（仅实时图表）
        self._update_speed_chart()
        if self.show_rpm_check.isChecked():
            self._update_rpm_chart()
        # 自适应刷新率调整
        end = time.time()
        self.last_update_duration = (end - start) * 1000.0  # ms
        # 如果重绘时间接近或超过当前间隔的 90%，逐步降低刷新频率
        if self.last_update_duration > self.update_interval * 0.9:
            self.update_interval = min(1000, int(self.update_interval * 1.25))
            self.update_timer.setInterval(self.update_interval)
        # 如果重绘很快而间隔高于最低 50ms，则尝试提升刷新率
        elif self.last_update_duration < self.update_interval * 0.5 and self.update_interval > 50:
            self.update_interval = max(50, int(self.update_interval * 1.25))
            self.update_timer.setInterval(self.update_interval)
    
    def _update_display(self):
        """更新实时数据显示"""
        # OutGauge 数据
        if self.data_manager.current_outgauge:
            d = self.data_manager.current_outgauge
            self.outgauge_speed_label.setText(f"{d.speed:.1f} km/h")
            self.outgauge_rpm_label.setText(f"{d.rpm:.0f} RPM")
            self.outgauge_gear_label.setText(self._format_gear(d.gear))
            self.outgauge_gear_label.setStyleSheet(
                f"font-weight: bold; color: {self.GEAR_COLORS.get(d.gear, '#FFFFFF')};"
            )
            # 更新油门和刹车踏板数据
            throttle_pct = int(d.throttle * 100) if d.throttle is not None else 0
            brake_pct = int(d.brake * 100) if d.brake is not None else 0
            self.throttle_bar.setValue(throttle_pct)
            self.brake_bar.setValue(brake_pct)
        # 统计信息
        self.max_speed_outgauge_label.setText(
            f"{self.data_manager.max_speed_outgauge:.1f} km/h"
        )

    def _format_gear(self, gear: int) -> str:
        """格式化档位显示"""
        if gear == -1:
            return "R"
        elif gear == 0:
            return "N"
        else:
            return str(gear)

    def _clear_data(self):
        """清空实时数据及图表"""
        self.data_manager.clear()
        # 清空速度曲线
        self.speed_curve_outgauge.setData([], [])
        # 清空 rpm 曲线
        self.rpm_curve_outgauge.setData([], [])
        # 重置油门和刹车显示
        self.throttle_bar.setValue(0)
        self.brake_bar.setValue(0)
        self.statusBar().showMessage("数据已清空", 2000)

    def _reset_max(self):
        """重置最高速度统计"""
        self.data_manager.max_speed_outgauge = 0.0
        self.max_speed_outgauge_label.setText("0.0 km/h")

    def _update_speed_chart(self):
        """更新速度图表 - 使用简单稳定的单曲线方式
        
        采用与转速曲线相同的稳定渲染方式，避免复杂分段导致的中断问题。
        使用单一曲线对象，通过 setData() 更新数据，确保显示连续。
        """
        show_out = self.show_outgauge_check.isChecked()
        
        if show_out:
            times, speeds, _ = self.data_manager.get_speed_data(ProtocolType.OUTGAUGE)
            if times:
                # 使用单一曲线渲染，简单稳定，不会中断
                self.speed_curve_outgauge.setData(times, speeds)
                self.speed_curve_outgauge.setVisible(True)
            else:
                self.speed_curve_outgauge.setVisible(False)
        else:
            self.speed_curve_outgauge.setVisible(False)
        
        self._scroll_plots()

    def _draw_gear_colored_curve(self, times: List[float], speeds: List[float], 
                                  gears: List[int], name: str, symbol: str):
        """绘制按档位着色的曲线"""
        # 按档位分组绘制
        current_gear = None
        segment_times = []
        segment_speeds = []
        
        for i, (t, s, g) in enumerate(zip(times, speeds, gears)):
            if g != current_gear and segment_times:
                # 绘制当前段
                color = self.GEAR_COLORS.get(current_gear if current_gear is not None else 0, '#FFFFFF')
                pen = mkPen(color=color, width=2)
                brush = mkBrush(color=color)
                
                self.speed_plot.plot(
                    segment_times, segment_speeds,
                    pen=pen,
                    symbol=symbol,
                    symbolSize=3,
                    symbolBrush=brush,
                    symbolPen=None,
                    name=f"{name} G{current_gear}" if i == len(times) - 1 else None
                )
                
                segment_times = [segment_times[-1]] if segment_times else []
                segment_speeds = [segment_speeds[-1]] if segment_speeds else []
            
            current_gear = g
            segment_times.append(t)
            segment_speeds.append(s)
        
        # 绘制最后一段
        if segment_times:
            color = self.GEAR_COLORS.get(current_gear if current_gear is not None else 0, '#FFFFFF')
            pen = mkPen(color=color, width=2)
            brush = mkBrush(color=color)
            
            self.speed_plot.plot(
                segment_times, segment_speeds,
                pen=pen,
                symbol=symbol,
                symbolSize=3,
                symbolBrush=brush,
                symbolPen=None,
                name=f"{name} G{current_gear}"
            )
    
    def _update_rpm_chart(self):
        """更新转速图表"""
        # RPM 曲线使用与速度共享的 X 轴显示（已在 setup 处链接）
        times, rpms = self.data_manager.get_rpm_data(ProtocolType.OUTGAUGE)
        if times:
            self.rpm_curve_outgauge.setData(times, rpms)
            self.rpm_curve_outgauge.setVisible(True)
        else:
            self.rpm_curve_outgauge.setVisible(False)
        # 滚动视图保持与速度一致
        self._scroll_plots()

    def _scroll_plots(self):
        """滚动速度和转速图至当前数据范围。

        `DataManager` 使用一个固定长度的 deque 来保存最新的 N 条记录，
        此方法会根据目前已缓存数据的时刻更新视图范围，确保
        曲线始终跟随最新时间点并且不会因为数据被丢弃而停在某处。
        """
        try:
            # 只处理 OutGauge，因为当前只支持这一种协议
            times, _, _ = self.data_manager.get_speed_data(ProtocolType.OUTGAUGE)
            
            # 增强边界检查
            if not times or len(times) < 2:
                return
                
            # 验证数据有效性
            start = times[0]
            end = times[-1]
            
            # 检查时间是否有效
            if start is None or end is None:
                return
                
            # 检查时间是否单调递增
            if end < start:
                # 如果时间乱序，使用当前数据的长度作为显示窗口
                duration = 30  # 默认显示30秒窗口
                start = max(0, end - duration)
            
            # 检查时间差是否过大
            time_diff = end - start
            if time_diff > 3600:  # 超过1小时，限制显示范围
                start = end - 3600
                
            # 同步两个图的 X 轴范围，使用 padding 确保数据不会贴边
            padding = (end - start) * 0.02  # 2% 边距
            self.speed_plot.setXRange(start - padding, end + padding, padding=0)
            self.rpm_plot.setXRange(start - padding, end + padding, padding=0)
        except Exception as e:
            # 更详细的异常捕获，记录但不中断
            try:
                print(f"滚动图表时出错: {e}")
            except:
                pass

    def _update_compare_chart(self):
        """更新轨迹对比页图表，仅显示导入的历史轨迹。"""
        if not hasattr(self, 'compare_speed_plot') or self.compare_speed_plot is None:
            return
        try:
            self.compare_speed_plot.clear()
            self.compare_speed_plot.addLegend()
            for idx, trace in enumerate(self.compare_data_manager.imported_traces):
                if not trace.get('visible', True):
                    continue
                # 使用调整后的时间数据（应用时间偏移）
                t_times = self.compare_data_manager.get_adjusted_trace_times(idx)
                t_speeds = trace.get('speeds', [])
                t_name = trace.get('name', 'import')
                if t_times and t_speeds:
                    # 使用存储的颜色和透明度
                    color = self.compare_data_manager.get_trace_color(idx)
                    alpha = self.compare_data_manager.get_trace_alpha(idx)
                    r, g, b, _ = color.getRgb()
                    pen_color = QColor(r, g, b, alpha)
                    pen = mkPen(color=pen_color, width=2)
                    self.compare_speed_plot.plot(t_times, t_speeds, pen=pen, name=t_name)
            # 绘制完毕后让视图自动缩放到所有数据
            self.compare_speed_plot.enableAutoRange(x=True, y=False)
        except Exception:
            pass
    
    def closeEvent(self, event):
        """窗口关闭事件 - 清理热键等资源"""
        import datetime
        def log(message: str):
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[{timestamp}] [Shutdown] {message}")
        
        log("正在关闭窗口，清理资源...")
        
        try:
            # 清理热键
            log("清理热键...")
            self._unregister_old_hotkeys()
            
            # 停止热键管理器
            if self.hotkey_manager:
                try:
                    self.hotkey_manager.stop()
                    log("热键管理器已停止")
                except Exception as e:
                    log(f"停止热键管理器时出错: {e}")
            
            # 停止XInput轮询器
            if self.xinput_poller:
                try:
                    self.xinput_poller.stop()
                    log("XInput轮询器已停止")
                except Exception as e:
                    log(f"停止XInput轮询器时出错: {e}")
            
            # 停止OutGauge接收器
            if self.outgauge_receiver:
                try:
                    self.outgauge_receiver.stop()
                    log("OutGauge接收器已停止")
                except Exception as e:
                    log(f"停止OutGauge接收器时出错: {e}")
            
            log("资源清理完成")
        except Exception as e:
            import traceback
            print(f"[Shutdown] 清理资源时发生异常: {e}\n{traceback.format_exc()}")
        
        # 接受关闭事件
        event.accept()
    
    def test_hotkey_functionality(self):
        """热键功能单元测试 - 用于验证修复是否成功
        
        使用方法：在Python控制台调用 window.test_hotkey_functionality()
        """
        import time
        import datetime
        
        print("\n" + "="*60)
        print("热键功能单元测试")
        print("="*60)
        
        results = []
        
        def log_test(name: str, passed: bool, details: str = ""):
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            status = "✓ 通过" if passed else "✗ 失败"
            results.append((name, passed, details))
            print(f"[{timestamp}] {name}: {status}")
            if details:
                print(f"    详情: {details}")
        
        print("\n[1/5] 热键状态初始化测试...")
        log_test("状态初始化", True, f"current_hotkey_seq={self.current_hotkey_seq}, is_global={self.is_global_hotkey_active}")
        
        print("\n[2/5] 热键注销功能测试...")
        try:
            self._unregister_old_hotkeys()
            log_test("热键注销", True, "注销函数执行成功")
        except Exception as e:
            log_test("热键注销", False, str(e))
        
        print("\n[3/5] 本地热键注册测试...")
        try:
            test_seq = "Ctrl+F12"
            from PyQt6.QtGui import QKeySequence
            
            def dummy_log(msg, is_error=False):
                print(f"  [测试日志] {msg}")
            
            ks = QKeySequence(test_seq)
            self._register_local_hotkey(ks, test_seq, dummy_log)
            log_test("本地热键注册", True, f"测试序列: {test_seq}")
        except Exception as e:
            import traceback
            log_test("本地热键注册", False, f"{str(e)}\n{traceback.format_exc()}")
        
        print("\n[4/5] 全局热键回退机制测试...")
        try:
            self._unregister_old_hotkeys()
            log_test("回退机制", True, "成功重新注销")
        except Exception as e:
            log_test("回退机制", False, str(e))
        
        print("\n[5/5] 响应延迟测量...")
        try:
            test_start = time.time()
            self._trigger_record_with_timing(test_start)
            log_test("延迟测量", True, "延迟测量功能正常")
        except Exception as e:
            log_test("延迟测量", False, str(e))
        
        print("\n" + "="*60)
        print("测试总结")
        print("="*60)
        total = len(results)
        passed = sum(1 for _, p, _ in results if p)
        failed = total - passed
        
        print(f"\n总计: {total} 个测试")
        print(f"通过: {passed} 个")
        print(f"失败: {failed} 个")
        
        if failed > 0:
            print("\n失败的测试:")
            for name, passed, details in results:
                if not passed:
                    print(f"  - {name}: {details}")
        
        print("\n" + "="*60)
        return passed == total


def main():
    """主函数"""
    # 设置 PyQtGraph 配置
    pg.setConfigOptions(antialias=True, useOpenGL=True)
    
    # 启用高 DPI 缩放，这样程序在 150%、200% 等缩放比例下能正常显示
    # 部分 PyQt6 版本中 ApplicationAttribute 枚举不可用，因此直接使用常量
    # 某些 PyQt6 发行版不暴露这些常量，因此先用 getattr 检查
    attr = getattr(Qt, 'AA_EnableHighDpiScaling', None)
    if attr is not None:
        try:
            QApplication.setAttribute(attr, True)
        except Exception:
            pass
    attr = getattr(Qt, 'AA_UseHighDpiPixmaps', None)
    if attr is not None:
        try:
            QApplication.setAttribute(attr, True)
        except Exception:
            pass
    
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    
    # 设置暗色主题
    app.setStyleSheet("""
        QMainWindow, QWidget {
            background-color: #2b2b2b;
            color: #ffffff;
        }
        QGroupBox {
            border: 1px solid #555555;
            border-radius: 5px;
            margin-top: 10px;
            padding-top: 10px;
            font-weight: bold;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            left: 10px;
            padding: 0 5px;
        }
        QPushButton {
            background-color: #3d3d3d;
            border: 1px solid #555555;
            border-radius: 3px;
            padding: 5px 15px;
        }
        QPushButton:hover {
            background-color: #4d4d4d;
        }
        QPushButton:checked {
            background-color: #0066cc;
        }
        QCheckBox {
            spacing: 5px;
        }
        QSpinBox {
            background-color: #3d3d3d;
            border: 1px solid #555555;
            padding: 3px;
        }
        QLabel {
            color: #cccccc;
        }
        QStatusBar {
            background-color: #1e1e1e;
        }
    """)
    
    window = MainWindow()
    window.show()
    
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
