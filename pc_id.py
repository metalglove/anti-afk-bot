"""A stable ID for this PC, for the leaderboard server (and later for accounts, one PC each).

Windows makes a random MachineGuid when it's installed. The app never sends it: only its
SHA-256 together with a fixed text, which can't be turned back into the GUID or matched with
what another program makes of it. It changes when Windows is installed again.
"""
import functools
import hashlib

PREFIX = 'antiafk-device-v1:'  # the same in every version: another text means another ID


def machine_guid():
    """Windows' MachineGuid, or None (not Windows, or it can't be read)."""
    try:
        import winreg
        # The 64-bit registry, also if the app were ever 32-bit: it has a GUID of its own.
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography', 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            value, _ = winreg.QueryValueEx(key, 'MachineGuid')
    except (ImportError, OSError):
        return None
    return value if isinstance(value, str) else None


def hash_guid(guid):
    guid = (guid or '').strip().strip('{}').lower()
    if not guid.strip('0-'):  # empty or all zeros: not an ID
        return None
    return hashlib.sha256((PREFIX + guid).encode()).hexdigest()


@functools.lru_cache(maxsize=1)
def pc_id():
    """64 hex digits, or None when this PC has no usable GUID."""
    return hash_guid(machine_guid())
