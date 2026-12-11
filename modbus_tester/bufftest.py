"""Modbus buyuk data paketi (seri tampon / buffer) testi.

Test foyu MODBUS.DATA.PAKETI 5.1-5.3'e gore:
  * Ayni hatta bir veya birden fazla cihaz baglidir; cihazlarin ayarlari test oncesi kaydedilir.
  * Hatta, Modbus olmayan buyuk veri paketleri basilir:
      - sabit: belirli bir bayt degeri (orn. 0x5A) ve buyuklukte (orn. 4096) paketler,
      - rastgele: icerigi ve buyuklugu rastgele paketler.
  * Test, secilen her baud hizinda ayri ayri belirtilen sure boyunca kosar.
  * Belirli araliklarla ve her hizin sonunda paket basmaya ara verilip cihazlarin hala yanit
    verdigi (kilitlenmedigi) kontrol edilir.
  * Test sonunda cihazlar kilitlenmemeli, ayarlari degismemelidir: baslangic ve bitis ayar
    goruntusu (R/W registerlar) karsilastirilir.
"""
from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass, field, asdict
from typing import Callable, Dict, List, Optional

from .jobs import Job, Cancelled, OK, FAIL, WARN, SKIP, NA
from .rtu import LineSettings, ModbusClient, ModbusError, ModbusException
from .table import Register, default_comm_config, TR_MAP

TIME_WORDS = re.compile(r"SAAT|DAKIKA|SANIYE|TARIH|HOUR|MINUTE|SECOND|\bTIME\b|\bDATE\b|\bDAY\b|MONTH|YEAR|\bGUN\b|\bYIL\b|\bAY\b|RTC|COUNTER|SAYAC")


@dataclass
class PacketOptions:
    devices: str = ""               # hattaki cihaz adresleri, orn. "1,2" (bos = baglanti ayarindaki adres)
    bauds: str = ""                 # test edilecek hizlar, orn. "4800,9600,19200" (bos = mevcut hiz)
    baud_switch: str = "register"   # register: cihaz hizi Modbus ile degistirilir | manual: kullanici cihazdan degistirir
    pattern: str = "fixed"          # fixed | random
    fill_byte: int = 0x5A
    size: int = 4096                # sabit paket buyuklugu (bayt)
    min_size: int = 1               # rastgele modda en kucuk paket
    max_size: int = 4096            # rastgele modda en buyuk paket
    minutes_per_baud: float = 10.0
    gap_ms: int = 20                # paketler arasi bekleme
    check_interval_s: int = 30      # bu kadar saniyede bir kilitlenme kontrolu (0 = sadece her hizin sonunda)
    quiet_ms: int = 300             # kontrolden once hattin susmasi icin bekleme
    lock_retries: int = 5           # yanit yoksa kac kez (1 sn arayla) tekrar denenir
    check_register: int = 0         # kontrol icin okunacak register (0 = otomatik)
    compare_settings: bool = True
    restore: bool = True            # sonunda baslangic hizina don
    settle_ms: int = 1500
    apply_register: str = ""
    address_offset: int = 0
    read_fc: int = 3
    seed: Optional[int] = None

    @staticmethod
    def from_dict(d):
        o = PacketOptions()
        for k, v in (d or {}).items():
            if hasattr(o, k) and v is not None:
                cur = getattr(o, k)
                if isinstance(cur, bool):
                    v = v in (True, "true", "1", 1, "on", "True")
                elif isinstance(cur, int):
                    v = int(v)
                elif isinstance(cur, float):
                    v = float(v)
                setattr(o, k, v)
        return o


@dataclass
class PacketRow:
    no: int
    phase: str                      # Ön kontrol / Yük testi / Hız değişimi / Geri dönüş / Son kontrol
    baud: int
    device: int
    duration: float = 0.0
    packets: int = 0
    bytes: int = 0
    checks: int = 0
    checks_ok: int = 0
    no_response: int = 0
    lockups: int = 0
    max_silence_s: float = 0.0
    status: str = NA
    note: str = ""


@dataclass
class SettingDiff:
    device: int
    address: int
    name: str
    before: str
    after: str
    status: str
    note: str = ""


@dataclass
class PacketRun:
    start_settings: dict
    options: dict
    devices: List[int]
    bauds: List[int]
    started: str = ""
    finished: str = ""
    rows: List[PacketRow] = field(default_factory=list)
    diffs: List[SettingDiff] = field(default_factory=list)
    compared: Dict[str, int] = field(default_factory=dict)   # cihaz -> karsilastirilan register sayisi
    events: List[str] = field(default_factory=list)
    final_settings: str = ""
    aborted: str = ""
    summary: dict = field(default_factory=dict)

    def to_dict(self):
        d = asdict(self)
        return d


def parse_int_list(text: str) -> List[int]:
    out = []
    for part in re.split(r"[,;\s]+", str(text or "").strip()):
        if not part:
            continue
        if "-" in part[1:]:
            a, b = part.split("-", 1)
            out.extend(range(int(a, 0), int(b, 0) + 1))
        else:
            out.append(int(part, 0))
    return list(dict.fromkeys(out))


def is_time_like(name: str) -> bool:
    return bool(TIME_WORDS.search((name or "").translate(TR_MAP).upper()))


class PacketTester:
    def __init__(self, job: Job, regs: List[Register], start: LineSettings, opts: PacketOptions, sim_device=None,
                 prompt: Optional[Callable[[str], bool]] = None):
        self.job = job
        self.regs = regs
        self.start = start
        self.o = opts
        self.prompt = prompt
        self.client = ModbusClient(start, sim_device=sim_device)
        self.cur = start.copy()
        self.devices = parse_int_list(opts.devices) or [start.slave]
        self.bauds = parse_int_list(opts.bauds) or [start.baudrate]
        self.rng = random.Random(opts.seed)
        self.restoring = False
        self.baud_reg: Optional[int] = None
        self.baud_raw: Dict[int, int] = {}
        for p in default_comm_config(regs, start.slave):
            if p["kind"] == "baud":
                self.baud_reg = int(p["register"])
                self.baud_raw = {int(v["setting"]): int(v["raw"]) for v in p["values"]}
        self.check_reg = self._pick_check_reg()
        self.run = PacketRun(start_settings=start.to_dict(), options=asdict(opts), devices=self.devices, bauds=self.bauds,
                             started=time.strftime("%Y-%m-%d %H:%M:%S"))
        self.run.options["kontrol_registeri"] = self.check_reg
        self.run.options["baud_registeri"] = self.baud_reg or ""
        self.alive: Dict[int, bool] = {d: True for d in self.devices}

    # ------------------------------------------------------------ yardimcilar
    def pa(self, a: int) -> int:
        return a - self.o.address_offset

    def _check(self):
        if not self.restoring:
            self.job.check()

    def event(self, msg: str):
        line = time.strftime("%H:%M:%S ") + msg
        self.run.events.append(line)
        self.job.log(msg)

    def _pick_check_reg(self) -> int:
        if self.o.check_register:
            return int(self.o.check_register)
        for r in self.regs:
            if r.comm_param == "address":
                return r.address
        for r in self.regs:
            if r.readable and not r.skip and r.words == 1:
                return r.address
        return self.regs[0].address if self.regs else 0

    def _sleep(self, sec: float):
        end = time.monotonic() + sec
        while True:
            self._check()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    def poll(self, dev: int, retries: int = 1) -> Optional[int]:
        try:
            return self.client.read_registers(self.pa(self.check_reg), 1, function=3, slave=dev, retries=retries)[0]
        except ModbusError:
            return None

    def packet(self) -> bytes:
        o = self.o
        if o.pattern == "random":
            n = self.rng.randint(max(1, o.min_size), max(o.min_size, o.max_size, 1))
            return bytes(self.rng.getrandbits(8) for _ in range(n))
        return bytes([o.fill_byte & 0xFF]) * max(1, o.size)

    # ------------------------------------------------------------ ayar goruntusu
    def snapshot(self, dev: int) -> Dict[int, Optional[tuple]]:
        regs = [r for r in self.regs if r.access == "RW" and not r.skip and r.words >= 1]
        regs.sort(key=lambda r: r.address)
        out: Dict[int, Optional[tuple]] = {}
        i = 0
        while i < len(regs):
            self._check()
            grp = [regs[i]]
            end = regs[i].address + regs[i].words
            j = i + 1
            while j < len(regs) and regs[j].address == end and end + regs[j].words - grp[0].address <= 60:
                grp.append(regs[j])
                end += regs[j].words
                j += 1
            start = grp[0].address
            try:
                vals = self.client.read_registers(self.pa(start), end - start, function=3, slave=dev)
                for r in grp:
                    off = r.address - start
                    out[r.address] = tuple(vals[off:off + r.words])
            except ModbusError:
                for r in grp:
                    try:
                        out[r.address] = tuple(self.client.read_registers(self.pa(r.address), r.words, function=3, slave=dev))
                    except ModbusError:
                        out[r.address] = None
            i = j
        return out

    # ------------------------------------------------------------ hiz degisimi
    def switch_baud(self, baud: int, purpose: str) -> bool:
        if baud == self.cur.baudrate:
            return True
        prev = self.cur.copy()
        target = prev.copy(baudrate=baud)
        row = PacketRow(no=len(self.run.rows) + 1, phase=purpose, baud=baud, device=0)
        self.run.rows.append(row)
        t0 = time.time()
        if self.o.baud_switch == "manual" or self.baud_reg is None or baud not in self.baud_raw:
            why = "" if self.o.baud_switch == "manual" else " (tabloda bu hız için baud registerı/değeri bulunamadı)"
            self.event(f"Cihazların hızı elle {baud} baud yapılmalı{why}")
            if self.prompt is None or not self.prompt(
                    f"Hattaki tüm cihazların ({', '.join(map(str, self.devices))}) haberleşme hızını {baud} baud yapın "
                    f"(gerekirse enerjisini kesip verin), sonra Tamam'a basın.\n\nİptal: testi durdurur."):
                raise Cancelled()
            row.note = "Hız kullanıcı tarafından cihazdan değiştirildi. "
        else:
            raw = self.baud_raw[baud]
            self.client.reconfigure(prev)
            for d in self.devices:
                if not self.alive.get(d, True):
                    continue
                try:
                    self.client.write_register(self.pa(self.baud_reg), raw, slave=d)
                    self.event(f"Cihaz {d}: baud registerı {self.baud_reg} = {raw} ({baud}) yazıldı")
                except ModbusException as e:
                    row.note += f"Cihaz {d} hız değişikliğini reddetti: {e}. "
                except ModbusError as e:
                    self.event(f"Cihaz {d}: hız yazma yanıtı yok ({e}) — cihaz hızı hemen uygulamış olabilir")
                if self.o.apply_register.strip():
                    try:
                        a, _, v = self.o.apply_register.partition("=")
                        self.client.write_register(self.pa(int(a)), int(v or 1), slave=d)
                    except (ModbusError, ValueError) as e:
                        row.note += f"Uygulama registerı ({d}): {e}. "
            self._sleep(self.o.settle_ms / 1000.0)
        self.client.reconfigure(target)
        self.cur = target
        bad = []
        for d in self.devices:
            got = None
            for _ in range(3):
                got = self.poll(d, retries=1)
                if got is not None:
                    break
                self._sleep(0.5)
            if got is None:
                bad.append(d)
                self.alive[d] = False
            else:
                self.alive[d] = True
        row.duration = round(time.time() - t0, 1)
        row.checks = len(self.devices)
        row.checks_ok = len(self.devices) - len(bad)
        if bad:
            row.status = FAIL
            row.note += f"Yeni hızda ({baud}) yanıt vermeyen cihaz: {', '.join(map(str, bad))}."
        else:
            row.status = OK
            row.note += f"Tüm cihazlar {baud} baud'da yanıt veriyor."
        self.event(f"{purpose}: {prev.short()} -> {target.short()}  {row.status}  {row.note}")
        return not bad or len(bad) < len(self.devices)

    # ------------------------------------------------------------ yuk testi
    def health_check(self, rows: Dict[int, PacketRow], last_ok: Dict[int, float]):
        self._sleep(self.o.quiet_ms / 1000.0)
        for d in self.devices:
            r = rows[d]
            r.checks += 1
            got = self.poll(d, retries=1)
            if got is None:
                r.no_response += 1
                tries = 0
                while got is None and tries < self.o.lock_retries:
                    self._sleep(1.0)
                    tries += 1
                    got = self.poll(d, retries=0)
                if got is None:
                    if self.alive.get(d, True):
                        r.lockups += 1
                        self.event(f"HATA: cihaz {d} {self.cur.baudrate} baud'da paket sonrası {self.o.lock_retries + 1} denemede yanıt vermedi (kilitlenme?)")
                    self.alive[d] = False
                else:
                    self.event(f"UYARI: cihaz {d} ilk sorguya yanıt vermedi, {tries}. tekrarda yanıt verdi")
            if got is not None:
                r.checks_ok += 1
                if not self.alive.get(d, True):
                    self.event(f"Cihaz {d} yeniden yanıt vermeye başladı")
                self.alive[d] = True
                now = time.time()
                r.max_silence_s = max(r.max_silence_s, round(now - last_ok[d], 1))
                last_ok[d] = now

    def load_phase(self, baud: int, idx: int, total: int):
        o = self.o
        dur = max(0.0, o.minutes_per_baud) * 60.0
        rows = {d: PacketRow(no=0, phase="Yük testi", baud=baud, device=d) for d in self.devices}
        for d in self.devices:
            rows[d].no = len(self.run.rows) + 1
            self.run.rows.append(rows[d])
        self.job.set_phase(f"{baud} baud: büyük paket testi ({idx + 1}/{total})")
        desc = (f"0x{o.fill_byte:02X} × {o.size} bayt" if o.pattern == "fixed" else f"rastgele değer, {o.min_size}–{o.max_size} bayt")
        self.event(f"{baud} baud: {o.minutes_per_baud:g} dk boyunca paket basılıyor ({desc})")
        t0 = time.time()
        end = t0 + dur
        last_chk = t0
        last_ok = {d: t0 for d in self.devices}
        dead_at_start = {d for d in self.devices if not self.alive.get(d, True)}
        packets = nbytes = 0
        while time.time() < end:
            self._check()
            p = self.packet()
            self.client.send_raw(p)
            packets += 1
            nbytes += len(p)
            if o.gap_ms:
                time.sleep(o.gap_ms / 1000.0)
            now = time.time()
            if o.check_interval_s and now - last_chk >= o.check_interval_s and now < end:
                self.health_check(rows, last_ok)
                last_chk = time.time()
            self.job.progress = min(0.99, (idx + (time.time() - t0) / max(dur, 1)) / max(total, 1))
            for d in self.devices:
                rows[d].packets, rows[d].bytes = packets, nbytes
                rows[d].duration = round(time.time() - t0, 1)
        # her hizin sonunda kontrol
        self.health_check(rows, last_ok)
        for d in self.devices:
            r = rows[d]
            r.packets, r.bytes, r.duration = packets, nbytes, round(time.time() - t0, 1)
            if d in dead_at_start and r.checks_ok == 0:
                r.status = FAIL
                r.note = "Cihaz bu hızın başında da yanıt vermiyordu; paket etkisi değerlendirilemedi."
            elif r.lockups or r.checks_ok == 0 or not self.alive.get(d, True):
                r.status = FAIL
                r.note = (f"Cihaz paketler sırasında yanıt vermez hale geldi ({r.lockups} kez)."
                          + (" Hız sonunda hâlâ yanıt vermiyor." if not self.alive.get(d, True) else " Sonradan toparlandı."))
            elif r.no_response:
                r.status = WARN
                r.note = f"{r.no_response} kontrolde ilk sorguya yanıt yok, tekrarda yanıt verdi."
            else:
                r.status = OK
                r.note = f"{r.checks} kontrolün hepsinde yanıt verdi."
        self.event(f"{baud} baud bitti: {packets} paket, {nbytes} bayt; "
                   + ", ".join(f"cihaz {d}={rows[d].status}" for d in self.devices))

    # ------------------------------------------------------------ karsilastirma
    def compare(self, before: Dict[int, dict], volatile: Dict[int, set]):
        by = {r.address: r for r in self.regs}
        for d in self.devices:
            if d not in before:
                continue
            if self.poll(d, retries=2) is None:
                self.run.rows.append(PacketRow(no=len(self.run.rows) + 1, phase="Ayar karşılaştırma", baud=self.cur.baudrate,
                                               device=d, status=FAIL,
                                               note="Cihaz yanıt vermediği için ayarlar karşılaştırılamadı."))
                self.event(f"Cihaz {d}: yanıt yok, ayar karşılaştırması yapılamadı")
                continue
            self.job.set_phase(f"Cihaz {d}: ayarlar okunuyor (son)")
            after = self.snapshot(d)
            n = 0
            for a, bv in before[d].items():
                av = after.get(a)
                if bv is None:
                    continue
                n += 1
                if av == bv:
                    continue
                r = by[a]
                fmt = lambda v: "okunamadı" if v is None else ", ".join(str(x) for x in v)
                if a in volatile.get(d, set()):
                    st, note = SKIP, "Test başında da kendiliğinden değişen değer (saat/sayaç vb.), karşılaştırma dışı"
                elif av is None:
                    st, note = FAIL, "Test sonunda okunamadı"
                elif r.comm_param == "baud" and not self.o.restore:
                    st, note = WARN, "Hız testi gereği değişti (sonunda geri dönüş kapalı)"
                elif is_time_like(r.name):
                    st, note = WARN, "Zamanla değişen bir değer olabilir (saat/tarih/sayaç)"
                else:
                    st, note = FAIL, "Ayar test sırasında değişti"
                self.run.diffs.append(SettingDiff(device=d, address=a, name=r.name, before=fmt(bv), after=fmt(av),
                                                  status=st, note=note))
            self.run.compared[str(d)] = n
            bad = [x for x in self.run.diffs if x.device == d and x.status == FAIL]
            warn = [x for x in self.run.diffs if x.device == d and x.status == WARN]
            if bad:
                note = f"{len(bad)} ayar değişmiş: " + ", ".join(str(x.address) for x in bad[:15])
            elif warn:
                note = (f"Ayarlar aynı; {len(warn)} zamanla değişen değer farklı (saat/tarih/sayaç olabilir): "
                        + ", ".join(str(x.address) for x in warn[:15]))
            else:
                note = f"{n} R/W registerın hepsi test öncesiyle aynı."
            row = PacketRow(no=len(self.run.rows) + 1, phase="Ayar karşılaştırma", baud=self.cur.baudrate, device=d,
                            checks=n, checks_ok=n - len(bad), status=FAIL if bad else WARN if warn else OK, note=note)
            self.run.rows.append(row)
            self.event(f"Cihaz {d}: ayar karşılaştırma {row.status} — {row.note}")

    # ------------------------------------------------------------ ana akis
    def execute(self) -> PacketRun:
        run = self.run
        o = self.o
        before: Dict[int, dict] = {}
        volatile: Dict[int, set] = {}
        try:
            self.client.open()
            self.job.set_phase("Ön kontrol")
            self.event(f"Hat: {self.start.describe()}  cihazlar: {', '.join(map(str, self.devices))}  "
                       f"hızlar: {', '.join(map(str, self.bauds))}  kontrol registerı: {self.check_reg}")
            for d in self.devices:
                got = self.poll(d, retries=2)
                row = PacketRow(no=len(run.rows) + 1, phase="Ön kontrol", baud=self.cur.baudrate, device=d, checks=1,
                                checks_ok=0 if got is None else 1, status=FAIL if got is None else OK,
                                note="Cihaz yanıt vermiyor" if got is None else f"Yanıt var ({self.check_reg} = {got})")
                run.rows.append(row)
                self.alive[d] = got is not None
                self.event(f"Cihaz {d}: {row.note}")
            if not any(self.alive.values()):
                run.aborted = "Başlangıç ayarında hiçbir cihaz yanıt vermedi"
                return run
            if o.compare_settings:
                for d in self.devices:
                    if not self.alive[d]:
                        continue
                    self.job.set_phase(f"Cihaz {d}: ayarlar kaydediliyor")
                    s1 = self.snapshot(d)
                    self._sleep(1.0)
                    s2 = self.snapshot(d)
                    before[d] = s2
                    volatile[d] = {a for a in s1 if s1[a] != s2.get(a)}
                    ok = sum(1 for v in s2.values() if v is not None)
                    self.event(f"Cihaz {d}: {ok} R/W register kaydedildi"
                               + (f" ({len(volatile[d])} tanesi kendiliğinden değişiyor: "
                                  + ", ".join(map(str, sorted(volatile[d])[:10])) + ")" if volatile[d] else ""))
            for i, b in enumerate(self.bauds):
                self._check()
                if not self.switch_baud(b, f"Hız değişimi → {b}"):
                    self.event(f"{b} baud'da hiçbir cihaz yanıt vermedi, bu hız atlanıyor")
                    if not self.switch_baud(self.start.baudrate, "Geri dönüş"):
                        run.aborted = "Cihazlarla bağlantı kayboldu"
                        return run
                    continue
                self.load_phase(b, i, len(self.bauds))
        except Cancelled:
            run.aborted = "Kullanıcı tarafından durduruldu"
            self.event("Durduruldu")
        except ModbusError as e:
            run.aborted = f"Haberleşme hatası: {e}"
            self.event(run.aborted)
        finally:
            self.restoring = True
            try:
                if o.restore and self.cur.baudrate != self.start.baudrate:
                    self.job.set_phase("Başlangıç hızına dönülüyor")
                    try:
                        self.switch_baud(self.start.baudrate, "Geri dönüş")
                    except Cancelled:
                        pass
                if o.compare_settings and before:
                    self.compare(before, volatile)
                self.job.set_phase("Son kontrol")
                for d in self.devices:
                    got = self.poll(d, retries=2)
                    row = PacketRow(no=len(run.rows) + 1, phase="Son kontrol", baud=self.cur.baudrate, device=d, checks=1,
                                    checks_ok=0 if got is None else 1, status=FAIL if got is None else OK,
                                    note="Cihaz yanıt vermiyor (kilitlenmiş olabilir)" if got is None else "Yanıt var")
                    run.rows.append(row)
            except ModbusError as e:
                self.event(f"Son kontrol hatası: {e}")
            finally:
                self.restoring = False
                self.client.close()
                run.final_settings = self.cur.short()
                run.finished = time.strftime("%Y-%m-%d %H:%M:%S")
                run.summary = summarize_rows(run)
                self.job.progress = 1.0
        return run


def summarize_rows(run: PacketRun) -> dict:
    c = {k: 0 for k in (OK, WARN, FAIL, SKIP)}
    for r in run.rows:
        if r.status in c:
            c[r.status] += 1
    c["rows"] = len(run.rows)
    c["packets"] = sum(r.packets for r in run.rows if r.phase == "Yük testi" and r.device == (run.devices or [0])[0])
    c["bytes"] = sum(r.bytes for r in run.rows if r.phase == "Yük testi" and r.device == (run.devices or [0])[0])
    c["diffs"] = sum(1 for d in run.diffs if d.status == FAIL)
    c["result"] = FAIL if c[FAIL] or run.aborted else WARN if c[WARN] else OK
    return c


def run_packet_test(job: Job, regs, start: LineSettings, opts: PacketOptions, sim_device=None, prompt=None) -> PacketRun:
    pt = PacketTester(job, regs, start, opts, sim_device, prompt)
    job.result = pt.run
    return pt.execute()


def estimate_minutes(opts: PacketOptions, n_bauds: int) -> float:
    return max(0.0, opts.minutes_per_baud) * max(1, n_bauds)
