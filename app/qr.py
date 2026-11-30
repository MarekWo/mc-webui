"""QR codes as PNG bytes.

Drawn by qrcode's pypng writer (pure Python), not Pillow: drawing black
squares needs no image library, and on arm/v7 the image's Pillow lost libjpeg
to the Dockerfile's autoremove, so every QR code failed there.
"""

from io import BytesIO

import qrcode
from qrcode.image.pure import PyPNGImage

LOW = qrcode.constants.ERROR_CORRECT_L
MEDIUM = qrcode.constants.ERROR_CORRECT_M


def qr_png(text: str, box_size: int = 10, border: int = 4, error_correction: int = MEDIUM) -> bytes:
    qr = qrcode.QRCode(box_size=box_size, border=border, error_correction=error_correction,
                       image_factory=PyPNGImage)
    qr.add_data(text)
    qr.make(fit=True)
    buf = BytesIO()
    qr.make_image().save(buf)
    return buf.getvalue()
