from PIL import Image
import sys
import os

SRC = os.path.join(os.path.dirname(__file__), '..', 'CAR.ico')
DST = os.path.join(os.path.dirname(__file__), '..', 'CAR_converted.ico')

if not os.path.exists(SRC):
    print('Source icon not found:', SRC)
    sys.exit(1)

try:
    im = Image.open(SRC)
    # Convert and save as .ico with multiple sizes
    sizes = [(256,256),(128,128),(64,64),(48,48),(32,32),(16,16)]
    im.save(DST, format='ICO', sizes=sizes)
    print('Converted icon saved to', DST)
    sys.exit(0)
except Exception as e:
    print('Icon conversion failed:', e)
    sys.exit(2)
