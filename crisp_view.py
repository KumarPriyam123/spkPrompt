"""Show the shared screen at the display's real resolution.

The overlay is DPI-unaware, so on a scaled display Windows draws it at 96 DPI
and enlarges the result (pixel-doubled at 200%). Video drawn inside it loses
half its resolution. CrispView is a borderless popup, created per-monitor DPI
aware, that the overlay keeps exactly over its video area. Frames drawn into
it reach the screen pixel for pixel. Like the overlay, it is excluded from
screen capture; if that fails it is not used at all.

Every call must come from the Tk thread: the popup's messages are dispatched
by Tk's event loop.
"""
import ctypes
from contextlib import contextmanager
from ctypes import wintypes

WDA_EXCLUDEFROMCAPTURE = 0x00000011
PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
HTTRANSPARENT = -1
MA_NOACTIVATE = 3
LWA_ALPHA = 0x2
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOZORDER = 0x0004
SW_HIDE = 0
DIB_RGB_COLORS = 0
BLACK_BRUSH = 4

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON)]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wintypes.HDC), ("fErase", wintypes.BOOL), ("rcPaint", wintypes.RECT),
                ("fRestore", wintypes.BOOL), ("fIncUpdate", wintypes.BOOL),
                ("rgbReserved", ctypes.c_byte * 32)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wintypes.HGDIOBJ
gdi32.SetDIBitsToDevice.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT,
                                    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_CLASS_NAME = "SpeakerNotesCrispView"
_views = {}          # hwnd -> CrispView, for the shared window procedure
_registered = False


@contextmanager
def _physical_pixels():
    """Make Win32 calls on this thread see real screen pixels."""
    previous = user32.SetThreadDpiAwarenessContext(PER_MONITOR_AWARE_V2)
    try:
        yield
    finally:
        if previous:
            user32.SetThreadDpiAwarenessContext(previous)


def _window_proc(hwnd, message, wparam, lparam):
    view = _views.get(hwnd)
    if message == WM_NCHITTEST:
        return HTTRANSPARENT          # clicks and wheel go to the overlay underneath
    if message == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if message == WM_ERASEBKGND:
        return 1
    if message == WM_PAINT and view is not None:
        paint = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(paint))
        try:
            view._draw(hdc)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(paint))
        return 0
    return user32.DefWindowProcW(hwnd, message, wparam, lparam)


_PROC = WNDPROC(_window_proc)


def _register():
    global _registered
    if _registered:
        return True
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _PROC
    wc.hInstance = kernel32.GetModuleHandleW(None)
    wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
    wc.hbrBackground = gdi32.GetStockObject(BLACK_BRUSH)
    wc.lpszClassName = _CLASS_NAME
    _registered = bool(user32.RegisterClassExW(ctypes.byref(wc)))
    return _registered


def exclude_from_capture(hwnd):
    return bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))


class CrispView:
    """A capture-excluded popup over the overlay's video area. Use create()."""

    def __init__(self, owner_hwnd, hwnd):
        self.owner = owner_hwnd
        self.hwnd = hwnd
        self.size = (0, 0)           # client size in physical pixels
        self.visible = False
        self._placed = None
        self._alpha = None
        self._frame = None           # (width, height, BGRX bytes)
        self._header = BITMAPINFOHEADER()
        self._header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        self._header.biPlanes = 1
        self._header.biBitCount = 32

    @classmethod
    def create(cls, owner_hwnd):
        """Return a view, or None where it would not help or cannot be hidden from capture."""
        try:
            if not _register():
                return None
            with _physical_pixels():
                hwnd = user32.CreateWindowExW(
                    # Layered + transparent: invisible to hit-testing, so clicks
                    # and the overlay's own checks see the overlay underneath.
                    WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST,
                    _CLASS_NAME, "", WS_POPUP, 0, 0, 1, 1, owner_hwnd, None,
                    kernel32.GetModuleHandleW(None), None)
        except (AttributeError, OSError):
            return None                  # Windows older than 10 1607
        if not hwnd:
            return None
        view = cls(owner_hwnd, hwnd)
        if not exclude_from_capture(hwnd):
            user32.DestroyWindow(hwnd)
            return None
        _views[hwnd] = view
        return view

    def scale(self):
        """Physical pixels per overlay pixel (1.0 when Windows is not scaling the overlay)."""
        logical, physical = wintypes.RECT(), wintypes.RECT()
        user32.GetWindowRect(self.owner, ctypes.byref(logical))
        with _physical_pixels():
            user32.GetWindowRect(self.owner, ctypes.byref(physical))
        width = logical.right - logical.left
        return (physical.right - physical.left) / width if width > 0 else 1.0

    def place(self, x, y, width, height, alpha):
        """Cover the overlay area given in overlay (logical) screen coordinates."""
        if self._alpha != alpha:
            self._alpha = alpha
            user32.SetLayeredWindowAttributes(self.hwnd, 0, max(0, min(255, round(alpha * 255))), LWA_ALPHA)
        logical, physical = wintypes.RECT(), wintypes.RECT()
        user32.GetWindowRect(self.owner, ctypes.byref(logical))
        with _physical_pixels():
            user32.GetWindowRect(self.owner, ctypes.byref(physical))
            sx = (physical.right - physical.left) / max(1, logical.right - logical.left)
            sy = (physical.bottom - physical.top) / max(1, logical.bottom - logical.top)
            left = physical.left + round((x - logical.left) * sx)
            top = physical.top + round((y - logical.top) * sy)
            right = physical.left + round((x + width - logical.left) * sx)
            bottom = physical.top + round((y + height - logical.top) * sy)
            placed = (left, top, right - left, bottom - top)
            if placed != self._placed or not self.visible:
                self._placed = placed
                user32.SetWindowPos(self.hwnd, None, *placed,
                                    SWP_NOACTIVATE | SWP_NOZORDER | SWP_SHOWWINDOW)
                client = wintypes.RECT()
                user32.GetClientRect(self.hwnd, ctypes.byref(client))
                self.size = (client.right, client.bottom)
                user32.InvalidateRect(self.hwnd, None, False)
        self.visible = True

    def show(self, width, height, bgrx):
        self._frame = (width, height, bgrx)
        if not self.visible:
            return
        with _physical_pixels():
            hdc = user32.GetDC(self.hwnd)
            if hdc:
                try:
                    self._draw(hdc)
                finally:
                    user32.ReleaseDC(self.hwnd, hdc)

    def _draw(self, hdc):
        """Centre the frame, filling the margins black."""
        client_width, client_height = self.size
        if not self._frame:
            user32.FillRect(hdc, ctypes.byref(wintypes.RECT(0, 0, client_width, client_height)),
                            gdi32.GetStockObject(BLACK_BRUSH))
            return
        width, height, bgrx = self._frame
        left = max(0, (client_width - width) // 2)
        top = max(0, (client_height - height) // 2)
        black = gdi32.GetStockObject(BLACK_BRUSH)
        for margin in ((0, 0, client_width, top), (0, top + height, client_width, client_height),
                       (0, top, left, top + height), (left + width, top, client_width, top + height)):
            if margin[2] > margin[0] and margin[3] > margin[1]:
                user32.FillRect(hdc, ctypes.byref(wintypes.RECT(*margin)), black)
        self._header.biWidth = width
        self._header.biHeight = -height  # top-down rows
        gdi32.SetDIBitsToDevice(hdc, left, top, width, height, 0, 0, 0, height,
                                bgrx, ctypes.byref(self._header), DIB_RGB_COLORS)

    def hide(self):
        if self.visible:
            self.visible = False
            user32.ShowWindow(self.hwnd, SW_HIDE)

    def destroy(self):
        if self.hwnd:
            _views.pop(self.hwnd, None)
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None
            self.visible = False
