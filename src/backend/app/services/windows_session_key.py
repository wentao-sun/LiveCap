"""重复启动凭据存放在当前用户注册表，并以 Windows 用户身份加密。"""
import winreg

_ROOT = r"Software\DouyinLiveRecorderWeb\DesktopSessions"


def _protect(value, decrypt=False):
    import clr
    clr.AddReference("System.Security")
    from System import Array, Byte
    from System.Security.Cryptography import DataProtectionScope, ProtectedData

    transform = ProtectedData.Unprotect if decrypt else ProtectedData.Protect
    return bytes(transform(Array[Byte](value), None, DataProtectionScope.CurrentUser))


def publish(port, key):
    encrypted = _protect(key.encode("ascii"))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _ROOT) as registry:
        winreg.SetValueEx(registry, str(port), 0, winreg.REG_BINARY, encrypted)
    return encrypted


def read(port):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ROOT) as registry:
        encrypted, kind = winreg.QueryValueEx(registry, str(port))
    if kind != winreg.REG_BINARY:
        raise ValueError("桌面会话记录无效")
    return _protect(encrypted, decrypt=True).decode("ascii")


def remove(port, encrypted):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ROOT, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as registry:
            current, _ = winreg.QueryValueEx(registry, str(port))
            if current == encrypted:
                winreg.DeleteValue(registry, str(port))
    except FileNotFoundError:
        pass
