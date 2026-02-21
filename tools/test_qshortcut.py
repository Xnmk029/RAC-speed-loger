try:
    from PyQt6.QtWidgets import QShortcut
    print('QShortcut in QtWidgets')
except Exception as e:
    print('QtWidgets import failed:', repr(e))
try:
    from PyQt6.QtGui import QShortcut as QSG
    print('QShortcut in QtGui')
except Exception as e:
    print('QtGui import failed:', repr(e))
