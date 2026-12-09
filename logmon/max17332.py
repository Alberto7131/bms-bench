"""Small MAX17332 I2C monitor with guarded volatile charge and ship control.

The register map below follows the Arduino_MAX17332 library (Arduino SA, MPL-2.0;
copy in reference/arduino_max17332) cross-checked with an independent review
of the MAX17332 datasheet. It is NOT the MAX1726x map. The table `REGISTERS`
is the single source for addresses, scaling and meaning; docs/MAX17332_REGISTERS.md
is generated from it (`python -m logmon.max17332`). Normal sampling is read-only;
charge control uses volatile CommStat overrides; explicit host enable updates
shadow nProtCfg and applies it with a firmware restart. Ship mode
uses the volatile Config.SHIP command and never changes nonvolatile settings.

Registers are 9-bit: 0x000-0x0FF are read at the configured primary I2C
address, and 0x100-0x1FF (nonvolatile shadow block) at its paired secondary
address. The four I2CSid choices are supported below.
"""
from __future__ import annotations

import ctypes
import fcntl
import os
import time
from collections import deque
from dataclasses import dataclass

from .drivers.base import (CHARGE_HEARTBEAT, FAST_CAPACITY, HOST_CONTROL, READ, SHIP_MODE,
                           BatteryDriver)

I2C_RETRIES = 0x0701
I2C_TIMEOUT = 0x0702            # argument in units of 10 ms
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001
I2C_M_WR = 0x0000
ADDRESS_LOW = 0x36                 # I2CSid 0 primary (legacy name)
ADDRESS_HIGH = 0x0B                # I2CSid 0 secondary (legacy name)
ADDRESS_PAIRS = {
    0: (0x36, 0x0B),
    1: (0x76, 0x4B),
    2: (0x32, 0x0F),
    3: (0x72, 0x4F),
}
PRIMARY_ADDRESSES = tuple(primary for primary, _ in ADDRESS_PAIRS.values())
SECONDARY_BY_PRIMARY = dict(ADDRESS_PAIRS.values())
DEVICE_NAME = 0x4130            # DevName (0x021) of a MAX17332
COMMSTAT_REG = 0x061
STATUS_REG = 0x000
STATUS_ALLOW_CHARGE = 0xFFDF       # AllowChgB = 0; required every 1.4s when ParEn=1
CONFIG_REG = 0x00B
CONFIG_SHIP = 1 << 7
CONFIG2_REG = 0x0AB
CONFIG2_RESET = 0x8000             # configuration reset; applies shadow RAM, no NVM copy
HPROTCFG2_REG = 0x0F1
NPROTCFG_REG = 0x1D7
NPACKCFG_REG = 0x1C7
COMMSTAT_CHGOFF = 1 << 8
COMMSTAT_DISOFF = 1 << 9
COMMSTAT_PRESERVE_MASK = COMMSTAT_CHGOFF | COMMSTAT_DISOFF
COMMSTAT_HOST_ACCESS = 0x0000
COMMSTAT_WRITE_PROTECT = 0x00F9
NPROTCFG_CMOVRDEN = 1 << 10
NPROTCFG_DEEPSHPEN = 1 << 5
NPROTCFG_DEEPSHP2EN = 1 << 0
NCONFIG_REG = 0x1B0
NCONFIG_PBEN = 1 << 10
NPACKCFG_PAREN = 1 << 6
HPROTCFG2_CHGS = 1 << 0
HPROTCFG2_DISS = 1 << 1
CHGSTAT_MODE_MASK = 0x000F       # CC/CV/CP/CT indicate active charger control
CHARGER_CURRENT_THRESHOLD_A = 0.01
PROTSTATUS_BLOCKCHG = 1 << 7
PROTSTATUS_CHGWDT = 1 << 15


class I2CError(OSError):
    """A recoverable or terminal bus/device failure."""


class _Msg(ctypes.Structure):
    _fields_ = [("addr", ctypes.c_uint16), ("flags", ctypes.c_uint16),
                ("len", ctypes.c_uint16), ("buf", ctypes.c_void_p)]


class _RdwrData(ctypes.Structure):
    _fields_ = [("msgs", ctypes.POINTER(_Msg)), ("nmsgs", ctypes.c_uint32)]


class LinuxI2CBus:
    """Minimal word reader over /dev/i2c-N using only the standard library.

    Each register read is one combined transaction (write register, repeated
    start, read two bytes). The timeout is enforced by the kernel adapter
    (I2C_TIMEOUT), so a hung bus fails instead of blocking the sampler.
    """

    def __init__(self, bus: int, address: int, timeout_s: float = 0.25,
                 address_high: int | None = None):
        if not 0 <= bus <= 255:
            raise ValueError("I2C bus must be between 0 and 255")
        address_high = (SECONDARY_BY_PRIMARY.get(address, ADDRESS_HIGH)
                        if address_high is None else address_high)
        for a in (address, address_high):
            if not 0x03 <= a <= 0x77:
                raise ValueError("I2C address must be a 7-bit address")
        self.address_high = address_high
        if timeout_s <= 0:
            raise ValueError("I2C timeout must be positive")
        self.path = f"/dev/i2c-{bus}"
        self.address = address
        self.timeout_s = timeout_s
        self.fd = None

    def open(self):
        if self.fd is not None:
            return
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CLOEXEC)
            fcntl.ioctl(self.fd, I2C_TIMEOUT, max(1, round(self.timeout_s * 100)))
            fcntl.ioctl(self.fd, I2C_RETRIES, 1)
        except OSError as exc:
            self.close()
            raise I2CError(f"cannot open {self.path} at 0x{self.address:02x}: {exc}") from exc

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *_):
        self.close()

    def read_word_le(self, register: int) -> int:
        """Read a 16-bit little-endian register (9-bit address; >=0x100 uses the high address)."""
        if not 0 <= register <= 0x1FF:
            raise ValueError("register must be a 9-bit address")
        address = self.address if register < 0x100 else self.address_high
        self.open()
        wbuf = (ctypes.c_uint8 * 1)(register & 0xFF)
        rbuf = (ctypes.c_uint8 * 2)()
        msgs = (_Msg * 2)(
            _Msg(address, 0, 1, ctypes.cast(wbuf, ctypes.c_void_p)),
            _Msg(address, I2C_M_RD, 2, ctypes.cast(rbuf, ctypes.c_void_p)))
        try:
            fcntl.ioctl(self.fd, I2C_RDWR, bytes(_RdwrData(msgs, 2)))
        except OSError as exc:
            raise I2CError(f"read register 0x{register:03x} failed: {exc}") from exc
        return rbuf[0] | (rbuf[1] << 8)

    def write_word_le(self, register: int, value: int) -> None:
        """Write one volatile register word; callers must enforce safety policy."""
        if not 0 <= register <= 0x1FF or not 0 <= value <= 0xFFFF:
            raise ValueError("register/value out of range")
        address = self.address if register < 0x100 else self.address_high
        self.open()
        buf = (ctypes.c_uint8 * 3)(register & 0xFF, value & 0xFF, value >> 8)
        msg = (_Msg * 1)(_Msg(address, I2C_M_WR, 3, ctypes.cast(buf, ctypes.c_void_p)))
        try:
            fcntl.ioctl(self.fd, I2C_RDWR, bytes(_RdwrData(msg, 1)))
        except OSError as exc:
            raise I2CError(f"write register 0x{register:03x} failed: {exc}") from exc


STATUS_BITS = {15: "PA", 14: "Smx", 13: "Tmx", 12: "Vmx", 11: "CA", 10: "Smn", 9: "Tmn", 8: "Vmn",
               7: "dSOCi", 6: "Imx", 5: "AllowChgB", 2: "Imn", 1: "POR"}
STATUS_POR = 0x0002            # Status.POR: gauge reset, values not yet trustworthy
FPROT_ISDIS = 0x0020           # FProtStat.IsDis: set while discharging (Arduino isCharging())
VOLTAGE_LSB_V = 78.125e-6
CURRENT_LSB_V = 1.5625e-6      # volts across the sense resistor
TEMP_LSB_C = 1 / 256.0
PERCENT_LSB = 1 / 256.0
TIME_LSB_S = 5.625
CAPACITY_LSB_VH = 5e-6         # volt-hours across the sense resistor
RSENSE_LSB_MOHM = 1.0
RSENSE_MIN_MOHM = 0.5            # a programmed RSense outside this range is not trusted
RSENSE_MAX_MOHM = 100.0


@dataclass(frozen=True)
class Reg:
    name: str
    addr: int                  # 9-bit address
    group: str                 # "fast" | "slow" | "once"
    kind: str                  # u16 | s16 | bits
    field: str                 # key in the stored row ("" = folded into another field)
    unit: str
    scale: str                 # human-readable scaling
    meaning: str
    confidence: str            # where the address/scale is confirmed


REGISTERS = (
    Reg("Status", 0x000, "fast", "bits", "fault_flags", "bits", "raw",
        "Alert/status bits (see STATUS_BITS); POR=bit1 set after any reset", "Arduino lib + review"),
    Reg("RepSOC", 0x006, "fast", "u16", "soc_pct", "%", "raw/256", "Reported state of charge", "Arduino lib"),
    Reg("VCell", 0x01A, "fast", "u16", "voltage_v", "V", "raw*78.125uV", "Instantaneous cell voltage", "Arduino lib + review"),
    Reg("Temp", 0x01B, "fast", "s16", "temperature_c", "degC", "signed raw/256",
        "Temperature (thermistor or die, per configuration)", "Arduino lib + review"),
    Reg("Current", 0x01C, "fast", "s16", "current_a", "A", "signed raw*1.5625uV/Rsense",
        "Instantaneous current; negative = discharge", "Arduino lib + review"),
    Reg("AvgVCell", 0x019, "slow", "u16", "avg_voltage_v", "V", "raw*78.125uV", "Averaged cell voltage", "review"),
    Reg("IChgTerm", 0x01E, "fast", "s16", "ichg_term_a", "A", "signed raw*1.5625uV/Rsense",
        "Live charge-termination current threshold; not measured charging current", "MAX17332 datasheet"),
    Reg("AvgCurrent", 0x01D, "fast", "s16", "avg_current_a", "A", "signed raw*1.5625uV/Rsense", "Averaged current", "review"),
    Reg("AvgTA", 0x016, "slow", "s16", "avg_temperature_c", "degC", "signed raw/256", "Averaged temperature", "review"),
    Reg("VCellRep", 0x012, "slow", "u16", "voltage_rep_v", "V", "raw*78.125uV",
        "Reported cell voltage (used by the Arduino library as its headline voltage)", "Arduino lib"),
    Reg("CurrRep", 0x022, "fast", "s16", "current_rep_a", "A", "signed raw*1.5625uV/Rsense",
        "Reported current (used by the Arduino library as its headline current)", "Arduino lib"),
    Reg("RepCap", 0x005, "slow", "u16", "rep_cap_mah", "mAh", "raw*5uVh/Rsense", "Reported remaining capacity", "review"),
    Reg("FullCapRep", 0x010, "slow", "u16", "full_cap_mah", "mAh", "raw*5uVh/Rsense", "Reported full capacity", "review"),
    Reg("TTE", 0x011, "slow", "u16", "tte_s", "s", "raw*5.625s", "Time to empty", "review"),
    Reg("TTF", 0x020, "slow", "u16", "ttf_s", "s", "raw*5.625s", "Time to full", "review"),
    Reg("Cycles", 0x017, "slow", "u16", "cycles_raw", "count", "raw (LSB not verified)",
        "Charge cycle counter; LSB must be confirmed before scaling", "review (scale unverified)"),
    Reg("Age", 0x007, "slow", "u16", "age_pct", "%", "raw/256", "Capacity vs. design capacity", "review"),
    Reg("ChgStat", 0x0A3, "slow", "bits", "chg_stat", "bits", "raw", "Charger state bits", "Arduino lib"),
    Reg("ProtStatus", 0x0D9, "slow", "bits", "prot_status", "bits", "raw", "Protection state bits", "Arduino lib"),
    Reg("ProtAlrt", 0x0AF, "slow", "bits", "prot_alrt", "bits", "raw", "Latched protection alerts", "Arduino lib"),
    Reg("FProtStat", 0x0DA, "slow", "bits", "fprot_stat", "bits", "raw",
        "Protection FET state; IsDis (0x0020) = discharging", "Arduino lib"),
    Reg("HProtCfg2", HPROTCFG2_REG, "fast", "bits", "hprot_cfg2", "bits", "raw",
        "Charge/discharge FET state; CHGs bit 0, DISs bit 1; 1 = on", "MAX17332 datasheet"),
    Reg("CommStat", COMMSTAT_REG, "fast", "bits", "comm_stat", "bits", "raw",
        "Volatile communication/FET override status; CHGOff is bit 8", "MAX17332 datasheet"),
    Reg("nProtCfg", NPROTCFG_REG, "fast", "bits", "nprot_cfg", "bits", "raw",
        "Protection configuration; CmOvrdEn is bit 10", "MAX17332 datasheet"),
    Reg("nBattStatus", 0x1A8, "slow", "bits", "nbatt_status", "bits", "raw",
        "Nonvolatile battery status; bit15 = permanent failure (high I2C address)", "Arduino lib"),
    Reg("RSense", 0x19C, "once", "u16", "rsense_mohm", "mOhm", "raw*1mOhm",
        "Programmed sense resistor, read once to scale current/capacity (high I2C address)", "Arduino lib"),
    Reg("DevName", 0x021, "once", "u16", "", "id", "raw", "Device ID, expected 0x4130", "Arduino lib"),
)
BY_NAME = {r.name: r for r in REGISTERS}


def signed_word(raw: int) -> int:
    return raw - 0x10000 if raw & 0x8000 else raw


def decode_voltage_v(raw: int) -> float:
    return raw * VOLTAGE_LSB_V


def decode_temperature_c(raw: int) -> float:
    return signed_word(raw) * TEMP_LSB_C


def decode_soc_pct(raw: int) -> float:
    return raw * PERCENT_LSB


def decode_current_a(raw: int, sense_resistor_mohm: float) -> float:
    if sense_resistor_mohm <= 0:
        raise ValueError("sense resistor must be positive")
    return signed_word(raw) * CURRENT_LSB_V / (sense_resistor_mohm / 1000.0)


def decode_capacity_mah(raw: int, sense_resistor_mohm: float) -> float:
    if sense_resistor_mohm <= 0:
        raise ValueError("sense resistor must be positive")
    return raw * CAPACITY_LSB_VH / (sense_resistor_mohm / 1000.0) * 1000.0


def decode_time_s(raw: int) -> float:
    return raw * TIME_LSB_S


def status_alerts(raw: int) -> list[str]:
    return [name for bit, name in STATUS_BITS.items()
            if raw & (1 << bit) and name not in ("POR", "dSOCi", "AllowChgB")]


class Max17332(BatteryDriver):
    """Read the measurement profile with bounded retries.

    The built-in driver for the MAX17332 (see drivers/base.py). Its write paths
    (host control, heartbeat, ship mode) are the only ones tested on hardware
    and refuse to run unless DevName identified the part."""
    name, chip, source = "max17332", "MAX17332", "max17332_i2c"
    capabilities = frozenset({READ, HOST_CONTROL, CHARGE_HEARTBEAT, SHIP_MODE, FAST_CAPACITY})

    def __init__(self, bus: LinuxI2CBus, sense_resistor_mohm: float = 10.0, retries: int = 2,
                 log=None):
        if retries < 0 or retries > 10:
            raise ValueError("retries must be between 0 and 10")
        if sense_resistor_mohm <= 0:
            raise ValueError("sense resistor must be positive")
        self.bus = bus
        self.sense_resistor_mohm = sense_resistor_mohm      # configured fallback
        self.rsense_mohm = None                             # programmed value, read once
        self.device_ok = None
        self.parallel_enabled = None
        self.retries = retries
        self.log = log
        # Safety notices (rejected RSense, refused heartbeat, ...) for the
        # owner to persist; bounded.
        self.notices: deque[str] = deque(maxlen=20)

    def probe(self) -> dict:
        """Read DevName (and the programmed sense resistor) once."""
        if self.device_ok is None:
            self._identify([])
        return {"ok": self.device_ok, "chip": self.chip, "rsense_mohm": self.rsense_mohm,
                "detail": "DevName matches" if self.device_ok else "DevName does not match a MAX17332"}

    def close(self) -> None:
        self.bus.close()

    def _notice(self, text: str) -> None:
        self.notices.append(text)
        if self.log is not None:
            try:
                self.log(text)
            except Exception:
                pass

    def _require_device(self) -> None:
        """Refuse any write (charge control, heartbeat, ship) unless the part
        at this address identified itself as a MAX17332 (DevName)."""
        if self.device_ok is None:
            self._identify([])
        if self.device_ok is not True:
            raise I2CError("device at this address is not identified as a MAX17332; write refused")

    def _read(self, register: int) -> int:
        delay = 0.02
        for attempt in range(self.retries + 1):
            try:
                return self.bus.read_word_le(register)
            except (I2CError, OSError):
                self.bus.close()
                if attempt >= self.retries:
                    raise
                time.sleep(delay)
                delay = min(delay * 2.0, 0.25)
        raise AssertionError("unreachable")

    def _identify(self, flags: list):
        """Once per session: confirm the part and read the programmed sense resistor."""
        name = self._read(BY_NAME["DevName"].addr)
        self.device_ok = name == DEVICE_NAME
        try:
            rs = self._read(BY_NAME["RSense"].addr) * RSENSE_LSB_MOHM
            if RSENSE_MIN_MOHM <= rs <= RSENSE_MAX_MOHM:
                self.rsense_mohm = rs
            else:
                self.rsense_mohm = None
                self._notice(f"programmed RSense {rs:g} mOhm is outside "
                             f"{RSENSE_MIN_MOHM:g}-{RSENSE_MAX_MOHM:g} mOhm; using the configured "
                             f"{self.sense_resistor_mohm:g} mOhm")
        except (I2CError, OSError):
            self.rsense_mohm = None

    @staticmethod
    def charge_control_from_raw(raw: dict) -> dict | None:
        if not all(k in raw for k in ("CommStat", "HProtCfg2", "nProtCfg")):
            return None
        result = {"override_enabled": bool(raw["nProtCfg"] & NPROTCFG_CMOVRDEN),
                "charge_allowed": not bool(raw["CommStat"] & COMMSTAT_CHGOFF),
                "charge_fet_on": bool(raw["HProtCfg2"] & HPROTCFG2_CHGS),
                "discharge_fet_on": bool(raw["HProtCfg2"] & HPROTCFG2_DISS),
                "ship_mode": Max17332.ship_mode_from_nprot(raw["nProtCfg"])}
        if "ProtStatus" in raw:
            result["prot_status"] = raw["ProtStatus"]
            result["block_charge"] = bool(raw["ProtStatus"] & PROTSTATUS_BLOCKCHG)
            result["charge_watchdog"] = bool(raw["ProtStatus"] & PROTSTATUS_CHGWDT)
        if "ProtAlrt" in raw:
            result["prot_alrt"] = raw["ProtAlrt"]
        if "Status" in raw:
            result["status"] = raw["Status"]
        if "nPackCfg" in raw:
            result["parallel_enabled"] = bool(raw["nPackCfg"] & NPACKCFG_PAREN)
        return result

    def charge_control(self) -> dict:
        raw = {"CommStat": self._read(COMMSTAT_REG),
               "HProtCfg2": self._read(HPROTCFG2_REG),
               "nProtCfg": self._read(NPROTCFG_REG),
               "ProtStatus": self._read(BY_NAME["ProtStatus"].addr),
               "ProtAlrt": self._read(BY_NAME["ProtAlrt"].addr),
               "Status": self._read(STATUS_REG),
               "nPackCfg": self._read(NPACKCFG_REG)}
        state = self.charge_control_from_raw(raw)
        assert state is not None
        return state

    @staticmethod
    def ship_mode_from_nprot(nprot: int) -> str:
        """Mode selected by a Config.SHIP command for the current shadow config."""
        if nprot & NPROTCFG_DEEPSHP2EN:
            return "deep_ship_2"
        if nprot & NPROTCFG_DEEPSHPEN:
            return "deep_ship"
        return "ship"

    def enter_ship_mode(self) -> dict:
        """Issue volatile Config.SHIP and verify it latched immediately.

        The caller must stop all subsequent polling. I2C activity is a wake
        source for Ship/DeepShip, so no final-state probe is performed.
        """
        self._require_device()
        nprot = self._read(NPROTCFG_REG)
        nconfig = self._read(NCONFIG_REG)
        before = self._read(CONFIG_REG)
        requested = before | CONFIG_SHIP
        comm = self._read(COMMSTAT_REG)
        overrides = comm & COMMSTAT_PRESERVE_MASK
        try:
            self.bus.write_word_le(COMMSTAT_REG, overrides)
            self.bus.write_word_le(COMMSTAT_REG, overrides)
            if self.bus.read_word_le(COMMSTAT_REG) & COMMSTAT_WRITE_PROTECT:
                raise I2CError("ship command write protection did not unlock")
            self.bus.write_word_le(CONFIG_REG, requested)
            readback = self.bus.read_word_le(CONFIG_REG)
        finally:
            try:
                self.bus.write_word_le(COMMSTAT_REG, overrides | COMMSTAT_WRITE_PROTECT)
            finally:
                self.bus.write_word_le(COMMSTAT_REG, overrides | COMMSTAT_WRITE_PROTECT)
        if not readback & CONFIG_SHIP:
            raise I2CError(f"Config.SHIP did not verify (0x{readback:04X})")
        mode = self.ship_mode_from_nprot(nprot)
        wake_sources = ["charge_source"]
        if mode != "deep_ship_2":
            wake_sources.insert(0, "i2c")
            if nconfig & NCONFIG_PBEN:
                wake_sources.insert(1, "pushbutton")
        return {"ship_mode": mode, "config_before": before,
                "config_readback": readback, "nprot_cfg": nprot,
                "pushbutton_wakeup": bool(nconfig & NCONFIG_PBEN),
                "wake_sources": wake_sources, "write_verified": True}

    def _commstat_pair(self, value: int) -> None:
        """No intervening reads between the two write-protection commands."""
        self.bus.write_word_le(COMMSTAT_REG, value)
        self.bus.write_word_le(COMMSTAT_REG, value)

    def _unlock_charge_control(self, overrides: int) -> None:
        self._commstat_pair(overrides)
        if self.bus.read_word_le(COMMSTAT_REG) & COMMSTAT_WRITE_PROTECT:
            raise I2CError("CommStat write protection did not unlock")

    def enable_host_control(self) -> dict:
        """Enable CmOvrdEn in shadow RAM and initially block charging.

        Apply the shadow setting with POR_CMD; never copy to NVM. Preserve
        every other nProtCfg bit and the existing discharge-off command.
        """
        return self._set_host_control(True)

    def disable_host_control(self) -> dict:
        """Clear CmOvrdEn in shadow RAM so the BMS firmware owns the FETs again.

        Clears the CHGOff command first (DISOff is preserved), applies with
        POR_CMD and never copies to NVM. Every other nProtCfg bit is kept.
        """
        return self._set_host_control(False)

    def _set_host_control(self, enable: bool) -> dict:
        self._require_device()
        nprot = self._read(NPROTCFG_REG)
        comm = self._read(COMMSTAT_REG)
        fets = (comm & COMMSTAT_DISOFF) | (COMMSTAT_CHGOFF if enable else 0)
        desired = (nprot | NPROTCFG_CMOVRDEN) if enable else (nprot & ~NPROTCFG_CMOVRDEN)
        try:
            self._unlock_charge_control(fets)
            if nprot != desired:
                self.bus.write_word_le(NPROTCFG_REG, desired)
                if self._read(NPROTCFG_REG) != desired:
                    raise I2CError("RAM nProtCfg.CmOvrdEn did not verify")
                self.bus.write_word_le(CONFIG2_REG, CONFIG2_RESET)
                deadline = time.monotonic() + 0.5
                while self._read(CONFIG2_REG) & CONFIG2_RESET:
                    if time.monotonic() >= deadline:
                        raise I2CError("configuration restart did not complete")
                    time.sleep(0.01)
                self._unlock_charge_control(fets)
        finally:
            self._commstat_pair(fets | COMMSTAT_WRITE_PROTECT)
        if self._read(COMMSTAT_REG) & (COMMSTAT_WRITE_PROTECT | COMMSTAT_PRESERVE_MASK) != (fets | COMMSTAT_WRITE_PROTECT):
            raise I2CError("CommStat lock / FET state did not verify")
        result = self.charge_control()
        if result["override_enabled"] != enable or (enable and result["charge_allowed"]):
            raise I2CError("host control state did not verify")
        if self._read(NPROTCFG_REG) != desired:
            raise I2CError("nProtCfg changed after configuration restart")
        result["write_verified"] = True
        return result

    def set_charge_allowed(self, allowed: bool) -> dict:
        """Change CHGOff only; host control must be explicitly enabled first."""
        self._require_device()
        if not self._read(NPROTCFG_REG) & NPROTCFG_CMOVRDEN:
            raise I2CError("Host control is disabled; turn Host control ON for this battery first")
        comm = self._read(COMMSTAT_REG)
        desired = (comm & COMMSTAT_DISOFF) | (0 if allowed else COMMSTAT_CHGOFF)
        try:
            self._unlock_charge_control(comm & COMMSTAT_PRESERVE_MASK)
            self._commstat_pair(desired)
            if self._read(COMMSTAT_REG) & COMMSTAT_PRESERVE_MASK != desired:
                raise I2CError("CommStat FET command did not verify")
        finally:
            self._commstat_pair(desired | COMMSTAT_WRITE_PROTECT)
        if self._read(COMMSTAT_REG) & (COMMSTAT_WRITE_PROTECT | COMMSTAT_PRESERVE_MASK) != (desired | COMMSTAT_WRITE_PROTECT):
            raise I2CError("CommStat lock / FET state did not verify")
        result = self.charge_control()
        if not result["override_enabled"] or result["charge_allowed"] != bool(allowed):
            raise I2CError("charge control write did not verify")
        result["write_verified"] = True
        return result

    def send_charge_heartbeat(self, trace: bool = False) -> dict | None:
        """Declare charge-source presence using the firmware's unlock sequence.

        When trace is enabled, return the value read after every command so the
        caller can persist an auditable transaction without changing the write
        sequence.

        CommStat is read-modify-written, so a corrupted read must not be
        written back: LogMon never sets DISOff, so when DISOff reads as 1 the
        register is read again and the heartbeat is refused (no writes) unless
        both reads agree. A confirmed DISOff (set by something else) is kept
        as it is, so the heartbeat never changes the discharge FET command.
        """
        self._require_device()
        comm_before = self.bus.read_word_le(COMMSTAT_REG)
        if comm_before & COMMSTAT_DISOFF:
            confirm = self.bus.read_word_le(COMMSTAT_REG)
            if (confirm & COMMSTAT_PRESERVE_MASK) != (comm_before & COMMSTAT_PRESERVE_MASK):
                self._notice(f"heartbeat skipped: CommStat read 0x{comm_before:04X} then 0x{confirm:04X} "
                             "(DISOff not confirmed); nothing written")
                raise I2CError("CommStat read inconsistent (DISOff); heartbeat not sent")
            if not getattr(self, "_disoff_noticed", False):
                self._disoff_noticed = True
                self._notice(f"CommStat.DISOff is set (0x{comm_before:04X}, confirmed by a second read); "
                             "LogMon did not set it; the heartbeat keeps it unchanged")
        else:
            self._disoff_noticed = False
        comm_restore = COMMSTAT_WRITE_PROTECT | (comm_before & COMMSTAT_PRESERVE_MASK)
        restore_1 = restore_2 = None
        steps = []

        def command(register: int, value: int):
            if register == COMMSTAT_REG:
                self._commstat_pair(value)
            else:
                self.bus.write_word_le(register, value)
            if trace:
                steps.append({"register": f"0x{register:03X}", "written": value,
                              "readback": self.bus.read_word_le(register)})

        if trace:
            steps.append({"register": f"0x{COMMSTAT_REG:03X}", "readback": comm_before,
                          "state": "before_unlock"})
        try:
            command(COMMSTAT_REG, comm_before & COMMSTAT_PRESERVE_MASK)
            command(STATUS_REG, STATUS_ALLOW_CHARGE)
        finally:
            try:
                command(COMMSTAT_REG, comm_restore)
                restore_1 = True
            finally:
                command(COMMSTAT_REG, comm_restore)
                restore_2 = True
        if not restore_1 or not restore_2:
            raise I2CError("failed to restore CommStat write protection")
        if trace:
            for name, register in (("ProtStatus", BY_NAME["ProtStatus"].addr),
                                   ("ProtAlrt", BY_NAME["ProtAlrt"].addr),
                                   ("HProtCfg2", HPROTCFG2_REG),
                                   ("nProtCfg", NPROTCFG_REG),
                                   ("nPackCfg", NPACKCFG_REG)):
                steps.append({"register": f"0x{register:03X}",
                              "readback": self.bus.read_word_le(register),
                              "state": name})
        return {"before": comm_before, "steps": steps} if trace else None

    def _decode(self, reg: Reg, raw: int, rs: float):
        if raw == 0xFFFF and reg.kind == "u16":     # signed 0xFFFF is a real -1 LSB reading
            return None
        f = reg.field
        if reg.kind == "bits":
            return raw
        if f.endswith("_mah"):
            return round(decode_capacity_mah(raw, rs), 1)
        if f.endswith("_s"):
            return round(decode_time_s(raw), 1)
        if f.endswith("_v"):
            return round(decode_voltage_v(raw), 4)
        if f.endswith("_a"):
            return round(decode_current_a(raw, rs), 4)
        if f.endswith("_c"):
            return round(decode_temperature_c(raw), 2)
        if f.endswith("_pct"):
            return round(raw * PERCENT_LSB, 2)
        if f == "cycles_raw":
            return raw
        return raw

    def read_rep_cap_mah(self) -> float | None:
        """RepCap alone (0.5 mAh per step at 10 mOhm), for the charge balancer."""
        raw = self._read(BY_NAME["RepCap"].addr)
        return self._decode(BY_NAME["RepCap"], raw, self.rsense_mohm or self.sense_resistor_mohm)

    def sample(self, include_raw: bool = False, slow: bool = False) -> dict:
        flags: list[str] = []
        if self.device_ok is None:
            self._identify(flags)
        if self.device_ok is False:
            flags.append("unexpected_device")
        if self.rsense_mohm is None:
            flags.append("rsense_from_config")
        rs = self.rsense_mohm or self.sense_resistor_mohm
        raw = {r.name: self._read(r.addr) for r in REGISTERS if r.group == "fast"}
        if raw["Status"] & STATUS_POR:
            flags.append("por")
        row = {"v": 1, "source": "max17332_i2c",
               "charge_fet_on": bool(raw["HProtCfg2"] & HPROTCFG2_CHGS),
               "discharge_fet_on": bool(raw["HProtCfg2"] & HPROTCFG2_DISS)}
        limits = {"voltage_v": (0.0, 6.0), "temperature_c": (-60.0, 150.0), "soc_pct": (0.0, 101.0)}
        for r in REGISTERS:
            if r.group != "fast":
                continue
            value = self._decode(r, raw[r.name], rs)
            row[r.field] = value
            if value is None:
                flags.append(f"bad_read:{r.field}")
            elif r.field in limits and not limits[r.field][0] <= value <= limits[r.field][1]:
                flags.append(f"out_of_range:{r.field}")
        # Keep the established compact `*_a` fields for compatibility while
        # retaining sub-mA precision for analysis. At 10 mOhm one ADC count is
        # 156.25 uA, which the legacy four-decimal amp value cannot represent.
        for name, field in (("Current", "current_ua"), ("AvgCurrent", "avg_current_ua"),
                            ("CurrRep", "current_rep_ua")):
            row[field] = round(decode_current_a(raw[name], rs) * 1_000_000.0, 3)
        row["quality"] = flags or ["valid"]
        alerts = status_alerts(raw["Status"])
        if alerts:
            row["alerts"] = alerts
        if slow:
            row["rsense_mohm"] = rs
            for r in REGISTERS:
                if r.group != "slow":
                    continue
                try:
                    word = self._read(r.addr)
                except (I2CError, OSError):
                    row[r.field] = None
                    if "slow_unavailable" not in flags:
                        flags.append("slow_unavailable")
                        row["quality"] = flags
                    continue
                raw[r.name] = word
                row[r.field] = self._decode(r, word, rs)
            # There is no separate adapter-present pin in the MAX17332
            # register map. Infer charger activity from named charger mode
            # bits or measured positive charge current.
            if "ChgStat" in raw:
                row["charger_present"] = bool(raw["ChgStat"] & CHGSTAT_MODE_MASK)
                if isinstance(row.get("current_a"), (int, float)):
                    row["charger_present"] |= row["current_a"] > CHARGER_CURRENT_THRESHOLD_A
            if "nPackCfg" in raw:
                self.parallel_enabled = bool(raw["nPackCfg"] & NPACKCFG_PAREN)
                row["parallel_enabled"] = self.parallel_enabled
        control = self.charge_control_from_raw(raw)
        if control is not None:
            row["charge_control"] = control
        if include_raw:
            row["raw_registers"] = {f"0x{BY_NAME[k].addr:03x}": v for k, v in raw.items()}
        return row


def bus_path(bus: int) -> str:
    return f"/dev/i2c-{bus}"


def markdown_table() -> str:
    lines = ["| Register | Addr | I2C | Group | Type | Stored as | Unit | Scaling | Meaning | Confirmed by |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in REGISTERS:
        lines.append(f"| {r.name} | 0x{r.addr:03X} | {'0x36' if r.addr < 0x100 else '0x0B'} | {r.group} | "
                     f"{r.kind} | {('`' + r.field + '`') if r.field else '-'} | {r.unit} | {r.scale} | "
                     f"{r.meaning} | {r.confidence} |")
    return "\n".join(lines)


if __name__ == "__main__":      # regenerate the table in docs/MAX17332_REGISTERS.md
    print(markdown_table())
