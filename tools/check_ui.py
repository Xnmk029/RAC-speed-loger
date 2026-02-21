from PyQt6.QtWidgets import QApplication
import sys
import traceback

missing = []

try:
    from main import MainWindow
except Exception as e:
    print('Failed to import MainWindow:', e)
    traceback.print_exc()
    sys.exit(2)

app = QApplication([])
win = MainWindow()
attrs = [
    'outgauge_port_spin', 'outgauge_addr_edit', 'outgauge_connect_btn',
    'show_outgauge_check', 'show_rpm_check', 'always_on_top_check',
    'outgauge_speed_label', 'outgauge_rpm_label', 'outgauge_gear_label',
    'clear_btn', 'reset_max_btn',
    'record_length_spin', 'record_btn', 'record_hotkey_edit', 'bind_hotkey_btn',
    'save_protocol_combo', 'save_log_btn', 'import_log_btn',
    'speed_plot', 'rpm_plot', 'import_list_widget', 'remove_import_btn', 'clear_imports_btn'
]
for a in attrs:
    if not hasattr(win, a):
        missing.append(a)

print('Missing widgets:', missing)
print('All attributes present:', len(missing)==0)

# Print type of tab widget children
try:
    tabs = win.findChild(type(win), None)
except Exception:
    pass

# Exit
sys.exit(0)
