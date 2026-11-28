"""程序图标：运行时用纯 Python 画出来，不需要带图片文件，也不需要图像库。

图案是「箭头存入托盘」，深蓝底 + 橙色箭头。同一份像素数据既给窗口/任务栏（Tk PhotoImage）用，
也给托盘图标（HICON）用。
"""
import base64
import ctypes
import ctypes.wintypes as wt
import struct
import zlib

from . import win32

gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
user32 = win32.user32

BG_TOP = (0x27, 0x37, 0x52)        # 背景色：上
BG_BOTTOM = (0x12, 0x1B, 0x2D)     # 背景色：下
GLYPH = (0xFF, 0x7A, 0x1A)         # 箭头：战地橙
TK_SIZES = (16, 32, 48)            # 窗口图标需要的几个尺寸


def _in_rounded_square(x, y):
    """点 (x, y)（0~1 坐标）是否落在圆角方形底色内。"""
    r = 0.22
    if r <= x <= 1 - r or r <= y <= 1 - r:
        return 0 <= x <= 1 and 0 <= y <= 1
    cx = r if x < r else 1 - r
    cy = r if y < r else 1 - r
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _in_glyph(x, y):
    """点 (x, y) 是否落在箭头图案内。"""
    if 0.45 <= x <= 0.55 and 0.20 <= y <= 0.52:                       # 箭头杆
        return True
    if 0.50 <= y <= 0.70 and abs(x - 0.5) <= (0.70 - y) * 1.1:        # 箭头头（三角形）
        return True
    if 0.20 <= x <= 0.30 or 0.70 <= x <= 0.80:                        # 托盘两侧
        return 0.50 <= y <= 0.84
    if 0.20 <= x <= 0.80:                                             # 托盘底
        return 0.74 <= y <= 0.84
    return False


def render(size, samples=4):
    """画一个 size×size 的图标，返回按行排列的 (r, g, b, a) 像素列表（长度 size*size）。

    每个像素取 samples×samples 个子采样点来抗锯齿。
    """
    pixels = []
    total = float(samples * samples)
    step = 1.0 / (size * samples)
    for py in range(size):
        t = (py + 0.5) / size
        bg = tuple(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t for i in range(3))
        for px in range(size):
            bg_hits = glyph_hits = 0
            for sy in range(samples):
                y = (py * samples + sy + 0.5) * step
                for sx in range(samples):
                    x = (px * samples + sx + 0.5) * step
                    if _in_rounded_square(x, y):
                        bg_hits += 1
                        if _in_glyph(x, y):
                            glyph_hits += 1
            if not bg_hits:
                pixels.append((0, 0, 0, 0))
                continue
            cover = bg_hits / total
            g = glyph_hits / float(bg_hits)      # 底色内被箭头占的比例
            color = tuple(int(GLYPH[i] * g + bg[i] * (1 - g) + 0.5) for i in range(3))
            pixels.append(color + (int(cover * 255 + 0.5),))
    return pixels


def _png_bytes(size, pixels):
    """把 RGBA 像素编码成 PNG。"""
    raw = bytearray()
    stride = size * 4
    rgba = bytearray()
    for r, g, b, a in pixels:
        rgba += bytes((r, g, b, a))
    for y in range(size):
        raw.append(0)                            # 每行开头的过滤器类型：None
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack('>IIBBBBB', size, size, 8, 6, 0, 0, 0)       # 8 位 RGBA
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(bytes(raw), 9))
            + chunk(b'IEND', b''))


def tk_images(root):
    """生成窗口图标用的 Tk PhotoImage 列表（从大到小）。调用方要保存返回值，否则会被回收。"""
    import tkinter
    images = []
    for size in sorted(TK_SIZES, reverse=True):
        png = _png_bytes(size, render(size))
        images.append(tkinter.PhotoImage(master=root, format='png', data=base64.b64encode(png).decode('ascii')))
    return images


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG), ('biPlanes', wt.WORD),
                ('biBitCount', wt.WORD), ('biCompression', wt.DWORD), ('biSizeImage', wt.DWORD),
                ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG), ('biClrUsed', wt.DWORD),
                ('biClrImportant', wt.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [('bmiHeader', _BITMAPINFOHEADER), ('bmiColors', wt.DWORD * 3)]


class _ICONINFO(ctypes.Structure):
    _fields_ = [('fIcon', wt.BOOL), ('xHotspot', wt.DWORD), ('yHotspot', wt.DWORD),
                ('hbmMask', wt.HBITMAP), ('hbmColor', wt.HBITMAP)]


win32._proto(gdi32.CreateDIBSection, wt.HBITMAP, wt.HDC, ctypes.POINTER(_BITMAPINFO), wt.UINT,
             ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
win32._proto(gdi32.CreateBitmap, wt.HBITMAP, ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p)
win32._proto(gdi32.DeleteObject, wt.BOOL, wt.HGDIOBJ)
win32._proto(user32.GetDC, wt.HDC, wt.HWND)
win32._proto(user32.ReleaseDC, ctypes.c_int, wt.HWND, wt.HDC)
win32._proto(user32.CreateIconIndirect, wt.HICON, ctypes.POINTER(_ICONINFO))
win32._proto(user32.DestroyIcon, wt.BOOL, wt.HICON)


def create_hicon(size=32):
    """按 size 画一个图标并转成 HICON（给托盘用）。用完要调 destroy_hicon。"""
    pixels = render(size)

    header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=size, biHeight=-size,
                               biPlanes=1, biBitCount=32)
    bmi = _BITMAPINFO()
    bmi.bmiHeader = header
    bits = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    try:
        hbm_color = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    finally:
        user32.ReleaseDC(None, hdc)
    bgra = bytearray(size * size * 4)
    for i, (r, g, b, a) in enumerate(pixels):
        bgra[i * 4:i * 4 + 4] = bytes((b, g, r, a))
    ctypes.memmove(bits, bytes(bgra), len(bgra))

    # 单色掩码：透明（alpha 为 0）的位置记 1
    stride = ((size + 31) // 32) * 4
    mask = bytearray(stride * size)
    for y in range(size):
        for x in range(size):
            if pixels[y * size + x][3] == 0:
                mask[(size - 1 - y) * stride + x // 8] |= 0x80 >> (x % 8)      # CreateBitmap 的位图自底向上
    hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, bytes(mask))

    info = _ICONINFO(fIcon=True, xHotspot=0, yHotspot=0, hbmMask=hbm_mask, hbmColor=hbm_color)
    hicon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(hbm_color)
    gdi32.DeleteObject(hbm_mask)
    return hicon


def destroy_hicon(hicon):
    if hicon:
        user32.DestroyIcon(hicon)
