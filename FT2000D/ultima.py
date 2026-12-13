#!/usr/bin/env python3
"""
Interfaccia personale per Yaesu FT-2000D con DX cluster, log QSO e PTT.

Funzioni:
- Radio via CAT (seriale) in un thread dedicato: frequenza, modo, S-meter.
- PTT con failsafe (abilitazione esplicita + timeout automatico).
- Client DX cluster (telnet) con spot in tempo reale; doppio click = sintonia.
- Log QSO in SQLite (qsolog.db) con esportazione ADIF.
- Waterfall audio: FFT dell'audio della radio (scheda audio del PC); click =
  frequenza del segnale, doppio click = centra il segnale a 1500 Hz (USB/LSB).
- Colorazione spot: nuovo paese / nuovo paese su banda / già lavorato.
  Per i paesi serve il file cty.dat (country-files.com) nella stessa cartella.
- Tab "Scope": scansione di un tratto di banda via CAT (S-meter a ogni passo),
  con gli spot del cluster sopra il grafico; click = sintonia.
- Tab "Panadapter": spettro e waterfall della banda da un RTL-SDR (tramite
  rtl_tcp), con la frequenza della radio, gli spot e click = sintonia.
- Tab "SDR / rigctl": ponte compatibile Hamlib (127.0.0.1:4533) perché SDR++,
  WSJT-X, programmi di log ecc. seguano la radio senza usare la porta COM.
- Tab "Comandi": cambio banda e modo, preamp/ATT/NB/NR/AGC, VFO, livelli
  (volume, RF, squelch, keyer) e invio manuale di comandi CAT.

Requisiti:  pip install pyserial numpy sounddevice
            (numpy serve per waterfall e panadapter, sounddevice per il waterfall;
             Tkinter e SQLite sono inclusi in Python)
Avvio:      python ft2000d_gui.py
"""
import collections
import datetime
import json
import math
import os
import queue
import re
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    print("Manca pyserial. Installalo con:  py -m pip install pyserial")
    input("Premi Invio per chiudere...")
    raise SystemExit

try:                              # opzionale: waterfall e panadapter
    import numpy as np
    NP_OK = True
except ImportError:
    np = None
    NP_OK = False
try:                              # opzionale: solo per il waterfall audio
    import sounddevice as sd
    AUDIO_OK = NP_OK
except (ImportError, OSError):   # OSError: libreria PortAudio mancante
    sd = None
    AUDIO_OK = False
try:                              # opzionale: sintonia del FUNcube (pip install hidapi)
    import hid
    HID_ERR = ""
    if not (hasattr(hid, "enumerate") and (hasattr(hid, "device") or hasattr(hid, "Device"))):
        hid, HID_ERR = None, "il modulo 'hid' installato non è quello giusto"
except (ImportError, OSError) as _e:
    hid, HID_ERR = None, str(_e)


def comando_pip(pacchetto):
    """Il comando pip per QUESTO Python (quello che sta facendo girare il programma)."""
    import sys
    return f'"{sys.executable}" -m pip install {pacchetto}'

QUI =os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(QUI, "qsolog.db")
CTY_PATH = os.path.join(QUI, "cty.dat")
TEMA_PATH = os.path.join(QUI, "tema.txt")   # (versioni vecchie: ora si usa impostazioni.json)
IMP_PATH = os.path.join(QUI, "impostazioni.json")   # impostazioni e posizione delle finestre
TX_TIMEOUT_MS = 60_000          # failsafe: rilascio automatico del PTT

# Temi colore: sfondo, testo, campi di input, colore frequenza, accento (pulsanti/selezione)
TEMI = {
    "Scuro":       dict(bg="#1e1e1e", fg="#dddddd", campo="#2b2b2b", freq="#00e676", accento="#3a7bd5",
                        lcd="#07120b", lcd2="#7fb89a"),
    "Chiaro":      dict(bg="#f0f0f0", fg="#000000", campo="#ffffff", freq="#7fd8ff", accento="#0078d7",
                        lcd="#16222c", lcd2="#a9c4d6"),
    "Ambra radio": dict(bg="#1a1208", fg="#ffcc66", campo="#2a1d0c", freq="#ffb000", accento="#8a5a00",
                        lcd="#120b02", lcd2="#c79a4a"),
    "Blu notte":   dict(bg="#0d1b2a", fg="#cfe3f5", campo="#1b2a3d", freq="#4fc3f7", accento="#2b6cb0",
                        lcd="#06101c", lcd2="#8fb3cf"),
}

# Tasti: neri con scritte verdi, in tutti i temi
TASTO_FONDO, TASTO_TESTO, TASTO_BORDO, TASTO_SOPRA = "#0a0a0a", "#00e676", "#1f3a2a", "#14241a"

# Colore delle cifre della frequenza (VFO) sul display, uguale per tutti i temi
VFO_COLORE = "#ff3b2f"

# Frontale: colori fissi, come su una radio vera
FR_FONDO = "#1d1f22"
K_FACCIA, K_PREMUTO, K_TESTO, K_SPENTO = "#34383d", "#50565e", "#e4e8ec", "#6a7178"
LED_OFF, LED_VERDE, LED_ARANCIO, LED_ROSSO = "#2a2e33", "#3ee36b", "#ffa31a", "#ff3b30"
PASSI = ["10", "100", "500", "1000", "5000", "10000"]      # passi della manopola in Hz
DIM_TESTO = {"Normale": 9, "Grande": 11, "Molto grande": 13}   # testo delle finestre (punti)


def mescola(c1, c2, t):
    """Colore intermedio fra c1 e c2 (t da 0 a 1)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def rett_pts(x1, y1, x2, y2, r):
    """Punti per un rettangolo con angoli arrotondati (create_polygon con smooth=True)."""
    return [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
            x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]

# S-meter: taratura tipica dei Yaesu (valore RM 0-255 -> dB rispetto a S9).
# È un'approssimazione: ogni radio può differire di qualche dB.
S_TARATURA = [(0, -54), (12, -48), (27, -42), (40, -36), (55, -30), (65, -24), (80, -18),
              (95, -12), (112, -6), (130, 0), (150, 10), (172, 20), (190, 30), (220, 40),
              (240, 50), (255, 60)]
S_MIN, S_MAX = -54, 60          # estremi della scala in dB rispetto a S9


def s_db(valore):
    for (x0, y0), (x1, y1) in zip(S_TARATURA, S_TARATURA[1:]):
        if valore <= x1:
            return y0 + (y1 - y0) * (max(valore, x0) - x0) / (x1 - x0)
    return S_MAX


def s_testo(db):
    if db < 2.5:
        return f"S{min(9, max(0, round(9 + db / 6)))}"
    return f"S9+{int(round(db / 5) * 5)}"


# ------------------------------------------------ display a 7 segmenti ---
# Colori fissi del display (come un LCD vero, indipendenti dal tema)
LCD_FONDO, LCD_TESTO, LCD_SPENTO = "#05080a", "#d6e2e8", "#1c262c"
LCD_FANTASMA = "#0e1417"        # segmenti spenti delle cifre: appena visibili
SEG_CIFRE = {"0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc",
             "5": "afgcd", "6": "afgedc", "7": "abc", "8": "abcdefg", "9": "abcdfg",
             "-": "g", " ": ""}


def segmenti_7(x, y, w, h, t, inclina=0.10):
    """Poligoni (punti piatti) dei 7 segmenti di una cifra, leggermente inclinata."""
    def p(px, py):
        return [x + px + (h - py) * inclina, y + py]

    g, o, m = t / 2, 1.0, h / 2

    def orizz(yy):
        pts = [(g + o, yy), (t + o, yy - g), (w - t - o, yy - g), (w - g - o, yy),
               (w - t - o, yy + g), (t + o, yy + g)]
        return sum((p(*q) for q in pts), [])

    def vert(xx, y0, y1):
        pts = [(xx, y0 + o), (xx + g, y0 + o + g), (xx + g, y1 - o - g), (xx, y1 - o),
               (xx - g, y1 - o - g), (xx - g, y0 + o + g)]
        return sum((p(*q) for q in pts), [])

    return {"a": orizz(g), "g": orizz(m), "d": orizz(h - g),
            "f": vert(g, g, m), "b": vert(w - g, g, m),
            "e": vert(g, m, h - g), "c": vert(w - g, m, h - g)}


class Cifre7:
    """Gruppo di cifre a 7 segmenti su un Canvas: 'D' = cifra grande, 'd' = piccola, '.' = punto."""

    def __init__(self, cv, x, y, schema, grande, piccola, colore):
        self.cv, self.colore, self.slot = cv, colore, []
        self.posizioni = []                 # (x0, x1) di ogni cifra, da sinistra
        hg, hp = grande[1], piccola[1]
        for s in schema:
            if s == ".":
                lato = max(3, grande[2] - 1)
                it = cv.create_rectangle(x + 1, y + hg - lato, x + 1 + lato, y + hg, width=0)
                self.slot.append(("p", it))
                x += lato + 6
                continue
            w, h, t = grande if s == "D" else piccola
            y0 = y + (hg - h)
            segs = {k: cv.create_polygon(*pts, width=0)
                    for k, pts in segmenti_7(x, y0, w, h, t).items()}
            self.slot.append(("c", segs))
            self.posizioni.append((x - 3, x + w + 3))
            x += w + (8 if s == "D" else 5)
        self.fine_x = x
        self._ultimo = None
        self.mostra(None)

    def mostra(self, cifre):
        """cifre: stringa con un carattere per ogni cifra (spazio = spenta), None = tutto spento."""
        chiave = (cifre, self.colore)
        if chiave == self._ultimo:
            return
        self._ultimo = chiave
        i = 0
        for tipo, it in self.slot:
            if tipo == "p":
                self.cv.itemconfig(it, fill=self.colore if cifre else LCD_FANTASMA)
                continue
            accesi = SEG_CIFRE.get(cifre[i], "") if cifre else ""
            for k, seg in it.items():
                self.cv.itemconfig(seg, fill=self.colore if k in accesi else LCD_FANTASMA)
            i += 1


def cifre_freq(hz):
    """14_074_350 -> '14' '074' '35' come stringa di 7 caratteri (MHz con spazio se < 10)."""
    mhz, resto = divmod(int(hz), 1_000_000)
    khz, h = divmod(resto, 1000)
    return f"{mhz:>2}"[-2:] + f"{khz:03d}" + f"{h // 10:02d}"

MODI = {"LSB": "1", "USB": "2", "CW": "3", "FM": "4", "AM": "5", "RTTY-L": "6",
        "CW-R": "7", "PKT-L": "8", "RTTY-U": "9", "PKT-FM": "A", "FM-N": "B",
        "PKT-U": "C"}
MODI_INV = {v: k for k, v in MODI.items()}

# Comandi CAT del tab "Comandi" (sintassi dal manuale CAT ufficiale FT-2000)
BS_CODICI = {"160m": "00", "80m": "01", "40m": "03", "30m": "04", "20m": "05",
             "17m": "06", "15m": "07", "12m": "08", "10m": "09", "6m": "10"}
GRUPPI_RX = [
    ("Preamplificatore", [("IPO", "PA00;"), ("AMP 1", "PA01;"), ("AMP 2", "PA02;")]),
    ("Attenuatore", [("Off", "RA00;"), ("6 dB", "RA01;"), ("12 dB", "RA02;"),
                     ("18 dB", "RA03;")]),
    ("Noise blanker", [("Off", "NB00;"), ("On", "NB01;"), ("Wide", "NB02;")]),
    ("Noise reduction", [("Off", "NR00;"), ("On", "NR01;")]),
    ("Filtro stretto", [("Off", "NA00;"), ("On", "NA01;")]),
    ("AGC", [("Off", "GT00;"), ("Fast", "GT01;"), ("Mid", "GT02;"),
             ("Slow", "GT03;"), ("Auto", "GT04;")]),
]
GRUPPO_VFO = [("A > B", "AB;"), ("Scambia A/B", "SV;"), ("VFO-A", "VS0;"), ("VFO-B", "VS1;")]
# (etichetta, prefisso comando, valore iniziale, minimo, massimo): sempre 3 cifre
LIVELLI = [("Volume AF", "AG0", 100, 0, 255), ("Guadagno RF", "RG0", 255, 0, 255),
           ("Squelch", "SQ0", 0, 0, 255), ("Velocita' keyer (WPM)", "KS", 20, 4, 60)]
CMD_TX = ("TX", "MX", "AC")     # comandi manuali che richiedono "Abilita TX"

# Modo usato quando si sintonizza uno spot digitale (FT8, RTTY, PSK...).
# Metti "USB" se non usi il modo DATA della radio.
MODO_DIGI = "PKT-U"
PAROLE_DIGI = ("FT8", "FT4", "PSK", "RTTY", "JS8", "MSK", "JT65", "OLIVIA", "DIGI")

# Modi della radio -> modi ADIF validi (LSB/USB diventano SSB + submode)
ADIF_MODO = {"CW-R": "CW", "RTTY-L": "RTTY", "RTTY-U": "RTTY", "FM-N": "FM",
             "PKT-FM": "FM", "PKT-L": "PKT", "PKT-U": "PKT"}

# Limiti larghi (tutte le regioni IARU) per classificare anche gli spot esteri
BANDE = {
    "160m": (1800, 2000), "80m": (3500, 4000), "60m": (5060, 5450),
    "40m": (7000, 7300), "30m": (10100, 10150), "20m": (14000, 14350),
    "17m": (18068, 18168), "15m": (21000, 21450), "12m": (24890, 24990),
    "10m": (28000, 29700), "6m": (50000, 54000),
}


def banda_di(khz):
    for nome, (a, b) in BANDE.items():
        if a <= khz <= b:
            return nome
    return "?"


# ----------------------------------------------------------------- radio ---

PTT_MODI = ["RTS", "DTR", "RTS invertito", "DTR invertito"]   # come la porta dell'interfaccia comanda il PTT
LINEE_COM = ["DTR e RTS spenti", "Solo RTS acceso", "Solo DTR acceso", "DTR e RTS accesi"]


class RadioWorker(threading.Thread):
    """Possiede la porta seriale: comandi in coda + polling periodico."""

    def __init__(self, porta, baud, stopbits, out_q, linee="Solo RTS acceso"):
        super().__init__(daemon=True)
        self.args = (porta, baud, stopbits)
        self.linee = linee
        self.out_q = out_q
        self.cmd_q = queue.Queue()
        self.ser = None
        self.cifre = 8              # cifre della frequenza nei comandi FA (FT-2000: 8)
        self._mancate, self._sospesi = {}, {}    # risposte mancate e comandi messi da parte
        self._fa_err = 0            # letture FA fallite di fila
        self._ultimo_tx = False     # ultimo stato TX letto dalla radio
        self.sweep_stop = threading.Event()

    def fa_cmd(self, hz):
        return f"FA{int(round(hz)):0{self.cifre}d};"

    def invia(self, cmd):
        self.cmd_q.put(cmd)

    def domanda(self, cmd, attesa=1.0):
        """Manda un comando che ha risposta e la aspetta (per la porta COM virtuale)."""
        r = queue.Queue()
        self.cmd_q.put(("domanda", cmd, r))
        try:
            return r.get(timeout=attesa)
        except queue.Empty:
            return ""

    def invia_raw(self, cmd):
        """Invia un comando e mostra la risposta della radio nella barra di stato."""
        self.cmd_q.put(("raw", cmd))

    def sweep(self, inizio_hz, fine_hz, passo_hz, attesa_s):
        """Scansione: S-meter letto a ogni passo, poi torna alla frequenza di partenza."""
        self.sweep_stop.clear()
        self.cmd_q.put(("sweep", inizio_hz, fine_hz, passo_hz, attesa_s))

    def ferma_sweep(self):
        self.sweep_stop.set()

    def stop(self):
        self.sweep_stop.set()
        self.cmd_q.put(None)

    def _sweep(self, inizio, fine, passo, attesa):
        m = re.match(r"\s*FA(\d{6,11});", self._query("FA;"))
        origine = int(m.group(1)) if m else None
        punti = []
        try:
            f = inizio
            while f <= fine and not self.sweep_stop.is_set():
                self.ser.write(self.fa_cmd(f).encode("ascii"))
                time.sleep(attesa)              # lascia assestare AGC e S-meter
                rm = self._query("RM1;")
                s = int(rm[3:6]) if rm.startswith("RM1") and rm[3:6].isdigit() else 0
                punti.append((f, s))
                self.out_q.put(("sweep_punto", (f, s)))
                f += passo
        finally:
            if origine:
                self.ser.write(self.fa_cmd(origine).encode("ascii"))
                time.sleep(0.05)
            self.out_q.put(("sweep_fine", punti))

    def _query(self, cmd):
        self.ser.reset_input_buffer()
        self.ser.write(cmd.encode("ascii"))
        return self.ser.read_until(b";").decode("ascii", errors="replace")

    # Stati mostrati sul display, letti uno per giro (a rotazione) per non rallentare.
    # Se la radio non risponde a un comando, quel comando non viene più chiesto.
    STATI = ["PA0", "RA0", "GT0", "NB0", "NR0", "NA0", "FB", "MD1"]
    MAX_MANCATE = 10            # risposte mancate di fila prima di smettere di chiedere
    RIPROVA_S = 30.0            # ...e dopo quanto riprovare comunque

    def _disponibile(self, chiave):
        """True se il comando va chiesto: non è stato 'messo da parte' o è ora di riprovare."""
        sospeso = self._sospesi.get(chiave)
        return sospeso is None or time.time() >= sospeso

    def _esito(self, chiave, risposto, nome):
        if risposto:
            if self._sospesi.pop(chiave, None) is not None and chiave == "TX":
                self.out_q.put(("status", "La radio ora risponde al comando TX;: "
                                          "pausa automatica in trasmissione attiva"))
            self._mancate[chiave] = 0
            return
        n = self._mancate.get(chiave, 0) + 1
        self._mancate[chiave] = n
        if n >= self.MAX_MANCATE:
            gia = chiave in self._sospesi
            self._sospesi[chiave] = time.time() + self.RIPROVA_S
            self._mancate[chiave] = self.MAX_MANCATE - 1     # al prossimo tentativo, un colpo solo
            if chiave == "TX" and not gia:
                self.out_q.put(("status", f"La radio non risponde al comando {nome}: la scritta TX "
                                          "e la pausa dello spettro funzionano solo con MOX/PTT del "
                                          "programma (riprovo ogni 30 s)"))

    def _poll_stato(self):
        if not hasattr(self, "_turno"):
            self._turno = 0
        attivi = [p for p in self.STATI if self._disponibile(p)]
        if not attivi:
            return
        pref = attivi[self._turno % len(attivi)]
        self._turno += 1
        r = self._query(pref + ";")
        ok = r.startswith(pref) and r.endswith(";") and len(r) > len(pref) + 1
        if ok:
            self.out_q.put(("stato", (pref, r[len(pref):-1])))
        self._esito(pref, ok, pref + ";")

    def _poll_tx(self):
        """TX0 = ricezione, TX1 = trasmissione via CAT, TX2 = trasmissione dalla radio (microfono/PTT)."""
        if not self._disponibile("TX"):
            return
        r = self._query("TX;")
        m = re.search(r"TX([012]);", r)
        if m:
            self._ultimo_tx = m.group(1) != "0"
            self.out_q.put(("tx_radio", self._ultimo_tx))
        self._esito("TX", bool(m), "TX;")

    def _poll(self):
        fa, md, rm = self._query("FA;"), self._query("MD0;"), self._query("RM1;")
        self._poll_tx()
        self._poll_stato()
        m = re.match(r"\s*FA(\d{6,11});", fa)
        hz = int(m.group(1)) if m else None
        if m:
            self.cifre = len(m.group(1))
            if self._fa_err >= 3:
                self.out_q.put(("status", "La radio risponde di nuovo"))
            self._fa_err = 0
        else:
            # una lettura persa ogni tanto è normale: avvisa solo se continua
            self._fa_err += 1
            if self._fa_err == 3 or self._fa_err % 20 == 0:
                quando = " durante la trasmissione" if self._ultimo_tx else ""
                self.out_q.put(("status", f"La radio non risponde{quando} "
                                          f"(FA -> {fa!r}). Se succede solo in TX: "
                                          "RF sul cavo CAT, metti ferriti sul cavo USB/seriale"))
        modo = MODI_INV.get(md[3]) if md.startswith("MD0") and len(md) >= 4 else None
        s = int(rm[3:6]) if rm.startswith("RM1") and rm[3:6].isdigit() else None
        self.out_q.put(("radio", (hz, modo, s)))

    def run(self):
        porta, baud, stopbits = self.args
        try:
            self.ser = serial.Serial(
                baudrate=baud, bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_TWO if stopbits == 2 else serial.STOPBITS_ONE,
                timeout=0.25,
            )
            # DTR/RTS impostati PRIMA di aprire: su certi cavi/interfacce fanno da PTT
            self.ser.dtr = self.linee in ("Solo DTR acceso", "DTR e RTS accesi")
            self.ser.rts = self.linee in ("Solo RTS acceso", "DTR e RTS accesi")
            self.ser.port = porta
            self.ser.open()
        except (serial.SerialException, ValueError) as e:
            self.out_q.put(("radio_err", (self, str(e))))
            return
        try:
            self.ser.write(b"TX0;")          # sicurezza: appena collegati, radio in ricezione
            time.sleep(0.05)
        except serial.SerialException:
            pass
        self.out_q.put(("status", f"Radio connessa (linee porta: {self.linee})"))
        ultimo = 0.0
        try:
            while True:
                try:
                    cmd = self.cmd_q.get(timeout=0.1)
                    if cmd is None:
                        break
                    if isinstance(cmd, tuple) and cmd[0] == "sweep":
                        self._sweep(*cmd[1:])
                    elif isinstance(cmd, tuple) and cmd[0] == "domanda":
                        cmd[2].put(self._query(cmd[1]))        # risposta a chi l'ha chiesta
                    elif isinstance(cmd, tuple):
                        risposta = self._query(cmd[1])
                        testo = f"{cmd[1]} -> {risposta or 'nessuna risposta'}"
                        self.out_q.put(("status", testo))
                        self.out_q.put(("risposta", testo))
                    else:
                        self.ser.write(cmd.encode("ascii"))
                        time.sleep(0.05)
                except queue.Empty:
                    pass
                if time.time() - ultimo >= 0.5:
                    ultimo = time.time()
                    self._poll()
        except serial.SerialException as e:
            self.out_q.put(("radio_err", (self, str(e))))
        finally:
            self.ser.close()


# --------------------------------------------------------------- cluster ---

SPOT_RE = re.compile(
    r"DX de\s+(\S+?):\s+(\d+(?:\.\d+)?)\s+(\S+)\s+(.*?)\s*(\d{4})Z", re.I
)
# righe della risposta a "sh/dx" (gli ultimi spot del nodo), es.
#   14074.0  JA1XYZ       4-Nov-2026 1012Z  FT8 -12dB                 <IK0ABC>
SHDX_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s+(\S+)\s+\d{1,2}-\w{3}-\d{4}\s+(\d{4})Z\s*(.*?)\s*<(\S+?)>", re.I
)
SHDX_N = 30                     # quanti spot recenti chiedere appena collegati


def eta_spot_min(ora, adesso=None):
    """Minuti passati dall'ora UTC 'HHMM' dello spot (gestisce la mezzanotte)."""
    if not (len(ora) == 4 and ora.isdigit()):
        return 0
    t = adesso or datetime.datetime.now(datetime.timezone.utc)
    m_ora = t.hour * 60 + t.minute
    m_spot = int(ora[:2]) * 60 + int(ora[2:])
    return (m_ora - m_spot) % 1440
IAC_RE = re.compile(rb"\xff[\xfb-\xfe].")


class ClusterClient(threading.Thread):
    def __init__(self, host, port, callsign, out_q):
        super().__init__(daemon=True)
        self.host, self.port, self.callsign, self.q = host, port, callsign, out_q
        self.stop_evt = threading.Event()
        self.sock = None
        self.connesso = False

    def stop(self):
        self.stop_evt.set()
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass

    def run(self):
        errore = False
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=10)
            self.sock.settimeout(1.0)
            self.connesso = True
            self.q.put(("status", f"Cluster connesso: {self.host}:{self.port}"))
            buf, logged, chiedi_recenti = "", False, 0
            while not self.stop_evt.is_set():
                if logged and chiedi_recenti and time.time() >= chiedi_recenti:
                    chiedi_recenti = 0                     # gli ultimi spot, per riempire subito
                    self.sock.sendall(f"sh/dx {SHDX_N}\r\n".encode("ascii"))
                try:
                    data = self.sock.recv(4096)
                except socket.timeout:
                    continue
                if not data:
                    break
                buf += IAC_RE.sub(b"", data).decode("latin-1").replace("\r", "")
                if not logged and re.search(r"(login|call)", buf[-200:], re.I):
                    self.sock.sendall((self.callsign + "\r\n").encode("ascii"))
                    logged, buf = True, ""
                    chiedi_recenti = time.time() + 3       # dopo il benvenuto del nodo
                    continue
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    m = SPOT_RE.search(line)
                    if m:
                        spotter, freq, dx, comm, ora = m.groups()
                        self.q.put(("spot", (ora, float(freq), dx, comm.strip(), spotter)))
                        continue
                    m = SHDX_RE.search(line)
                    if m:
                        freq, dx, ora, comm, spotter = m.groups()
                        self.q.put(("spot", (ora, float(freq), dx, comm.strip(), spotter)))
        except OSError as e:
            if not self.stop_evt.is_set():
                errore = True
                self.q.put(("status", f"Errore cluster: {e}"))
        finally:
            if not errore:          # non coprire il messaggio di errore
                self.q.put(("status", "Cluster disconnesso"))
            self.q.put(("cluster_closed", self))


# --------------------------------------------- ponte rigctl (Hamlib NET) ---
# Permette a SDR++, WSJT-X, programmi di log ecc. di seguire la radio
# collegandosi a questo programma (127.0.0.1:4533) invece che alla porta COM.

RIGCTL_PORTA = 4533          # 4532 resta libera per il Rigctl Server di SDR++
HAMLIB_MODI = {"USB": "USB", "LSB": "LSB", "CW": "CW", "CW-R": "CWR", "AM": "AM",
               "FM": "FM", "FM-N": "FMN", "RTTY-L": "RTTY", "RTTY-U": "RTTYR",
               "PKT-U": "PKTUSB", "PKT-L": "PKTLSB", "PKT-FM": "PKTFM"}
HAMLIB_INV = {v: k for k, v in HAMLIB_MODI.items()}
HAMLIB_BANDA = {"CW": 500, "CWR": 500, "AM": 6000, "FM": 12000, "FMN": 9000, "PKTFM": 12000}
# risposta minima a \dump_state (protocollo 0), richiesta dai client Hamlib all'apertura
DUMP_STATE = "\n".join([
    "0", "2", "2",
    "30000.000000 60000000.000000 0x1ff -1 -1 0x3 0x3",
    "0 0 0 0 0 0 0",
    "30000.000000 60000000.000000 0x1ff 5000 100000 0x3 0x3",
    "0 0 0 0 0 0 0",
    "0x1ff 10", "0 0",
    "0x1ff 2400", "0 0",
    "0", "0", "0", "0",
    "0", "0",
    "0", "0", "0", "0",
    "0", "0",               # has_get_parm, has_set_parm: senza, Hamlib resta in attesa
]) + "\n"
# formato "esteso" (comandi con + o ; davanti), usato da alcuni programmi di log
EXT_NOMI = {"f": "get_freq", "F": "set_freq", "m": "get_mode", "M": "set_mode",
            "t": "get_ptt", "T": "set_ptt", "v": "get_vfo", "V": "set_vfo",
            "s": "get_split_vfo", "S": "set_split_vfo"}
EXT_ETICHETTE = {"get_freq": ["Frequency"], "get_mode": ["Mode", "Passband"],
                 "get_ptt": ["PTT"], "get_vfo": ["VFO"], "get_split_vfo": ["Split", "TX VFO"],
                 "get_powerstat": ["Power Status"]}
ARG_VFO = re.compile(r"^(VFO[A-Z]?|Main\w*|Sub\w*|currVFO|MEM)$")


class RigctlServer(threading.Thread):
    def __init__(self, porta, stato, out_q):
        super().__init__(daemon=True)
        self.porta, self.stato, self.q = porta, stato, out_q
        self.ptt_ok = False                 # PTT dai programmi collegati
        self.stop_evt = threading.Event()
        self.sock = None
        self.n_client = 0
        self.attivo = False
        self._lock = threading.Lock()

    def stop(self):
        self.stop_evt.set()
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass

    def run(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name != "nt":     # su Windows permetterebbe di "rubare" una porta occupata
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", self.porta))     # solo questo PC
            self.sock.listen(5)
            self.sock.settimeout(1.0)
        except OSError as e:
            self.q.put(("rigctl_err", (self, str(e))))
            return
        self.attivo = True
        self.q.put(("status", f"Ponte rigctl in ascolto su 127.0.0.1:{self.porta}"))
        while not self.stop_evt.is_set():
            try:
                conn, _addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._cliente, args=(conn,), daemon=True).start()

    def _conta(self, d):
        with self._lock:
            self.n_client += d
            self.q.put(("rigctl_client", (self, self.n_client)))

    def _cliente(self, conn):
        self._conta(+1)
        try:
            conn.settimeout(1.0)
            buf = b""
            while not self.stop_evt.is_set():
                try:
                    data = conn.recv(1024)
                except socket.timeout:
                    continue
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    riga, buf = buf.split(b"\n", 1)
                    risposta = self.rispondi(riga.decode("ascii", "replace").strip())
                    if risposta is None:
                        return
                    conn.sendall(risposta.encode("ascii"))
        except OSError:
            pass
        finally:
            conn.close()
            self._conta(-1)

    def rispondi(self, riga):
        """Risposta testuale a un comando rigctl (None = chiudi la connessione)."""
        riga = riga.strip()
        if not riga:
            return ""
        ext, sep = False, "\n"
        if riga[0] == "+":
            ext, riga = True, riga[1:]
        elif riga[0] in ";|,":
            ext, sep, riga = True, riga[0], riga[1:]
        if not riga:
            return ""
        risposta = self._risposta(riga)
        cmd = riga.split()[0]
        if cmd not in ("f", "m", "t", "v", "s", "\\get_freq", "\\get_mode", "\\get_ptt",
                       "\\get_vfo", "\\get_split_vfo", "\\chk_vfo", "\\dump_state"):
            esito = "ok" if risposta and "RPRT -" not in risposta else (risposta or "").strip()
            self.q.put(("rigctl_log", (self, f"{riga}  ->  {esito}")))
        if not ext or risposta is None or cmd in ("\\dump_state", "\\chk_vfo"):
            return risposta
        nome = EXT_NOMI.get(cmd, cmd.lstrip("\\"))
        righe = [r for r in risposta.split("\n") if r]
        testa = f"{nome}:" + "".join(" " + a for a in riga.split()[1:]) + sep
        if righe and righe[-1].startswith("RPRT"):
            corpo, fine = "".join(r + sep for r in righe[:-1]), righe[-1]
        else:
            et = EXT_ETICHETTE.get(nome, [])
            corpo = "".join((f"{et[i]}: " if i < len(et) else "") + r + sep
                            for i, r in enumerate(righe))
            fine = "RPRT 0"
        return testa + corpo + fine + "\n"

    def _risposta(self, riga):
        cmd, *arg = riga.split()
        arg = [a for a in arg if not ARG_VFO.match(a)]      # es. "F VFOA 14074000"
        hz, modo, tx, radio_ok = self.stato()
        ok = "RPRT 0\n"

        def err(n):          # codici Hamlib: 1 parametro, 4 non implementato, 6 I/O, 9 rifiutato
            return f"RPRT -{n}\n"

        if cmd in ("q", "Q", "\\quit"):
            return None
        if cmd in ("f", "\\get_freq"):
            return f"{hz}\n" if hz else err(6)
        if cmd in ("F", "\\set_freq"):
            if not radio_ok:
                return err(6)
            try:
                f = float(arg[0])
            except (IndexError, ValueError):
                return err(1)
            if not 30_000 <= f <= 60_000_000:
                return err(1)
            self.q.put(("rig_freq", f))
            return ok
        if cmd in ("m", "\\get_mode"):
            if not modo:
                return err(6)
            m = HAMLIB_MODI.get(modo, "USB")
            return f"{m}\n{HAMLIB_BANDA.get(m, 2400)}\n"
        if cmd in ("M", "\\set_mode"):
            if not radio_ok:
                return err(6)
            if not arg or arg[0].upper() not in HAMLIB_INV:
                return err(1)
            self.q.put(("rig_mode", HAMLIB_INV[arg[0].upper()]))
            return ok
        if cmd in ("t", "\\get_ptt"):
            return f"{1 if tx else 0}\n"
        if cmd in ("T", "\\set_ptt"):
            if not self.ptt_ok:
                self.q.put(("status", "PTT rifiutato: spunta \"Consenti PTT dai programmi collegati\" "
                                      "nella scheda SDR++ / rigctl."))
                return err(9)
            try:
                acceso = int(arg[0]) != 0
            except (IndexError, ValueError):
                return err(1)
            self.q.put(("rig_ptt", acceso))
            return ok
        if cmd in ("v", "\\get_vfo"):
            return "VFOA\n"
        if cmd in ("s", "\\get_split_vfo"):
            return "0\nVFOA\n"
        if cmd in ("V", "\\set_vfo", "S", "\\set_split_vfo"):
            return ok
        if cmd == "\\chk_vfo":
            return "0\n"
        if cmd == "\\dump_state":
            return DUMP_STATE
        if cmd == "\\get_powerstat":
            return "1\n"
        if cmd == "\\get_lock_mode":         # Hamlib legge valore + RPRT (lo chiede prima di M)
            return "0\nRPRT 0\n"
        if cmd == "\\set_lock_mode":
            return ok
        return err(4)


# ------------------------------------------------- porta COM virtuale ---
# Per i programmi che sanno parlare con la radio solo da una porta COM (es. WRL CAT Control).
# Con com0com si crea una coppia di porte collegate tra loro (es. COM20 <-> COM21): questo
# programma apre COM20 e si comporta come la FT-2000D; l'altro programma apre COM21.
# Le domande vengono girate alla radio vera, così le risposte sono sempre quelle della radio.

class PortaVirtuale(threading.Thread):
    def __init__(self, porta, radio, stato, out_q):
        super().__init__(daemon=True)
        self.porta, self.radio, self.stato, self.q = porta, radio, stato, out_q
        self.ptt_ok = False
        self.usb_pkt = False                # USB chiesto dal programma -> PKT-U (audio dalla presa PACKET)
        self.stop_evt = threading.Event()
        self.ser = None
        self.n_comandi = 0
        self.ultimi = collections.deque(maxlen=6)   # ultimi scambi, per la diagnosi

    def stop(self):
        self.stop_evt.set()

    def gestisci(self, cmd):
        """Un comando CAT ricevuto (es. 'FA;', 'FA00014074000;', 'TX1;') -> risposta da rimandare."""
        cmd = cmd.strip().upper()
        if len(cmd) < 3 or not cmd.endswith(";") or not cmd[:2].isalpha():
            return ""
        nome, arg = cmd[:2], cmd[2:-1]
        radio = self.radio()
        if nome == "AI":                    # informazioni automatiche: le terrebbe occupata la radio
            return "AI0;" if not arg else ""
        if nome in ("TX", "MX"):
            if not arg:                     # domanda: stato della trasmissione
                _hz, _modo, tx, _ok = self.stato()
                return f"{nome}{1 if tx else 0};"
            acceso = arg != "0"
            self.q.put(("rig_ptt", acceso))   # passa dalle stesse sicure di WSJT-X (TX EN, 60 s)
            return ""
        if radio is None:
            return ""                       # come una radio spenta: nessuna risposta
        if self.usb_pkt and nome == "MD" and len(arg) == 2 and arg[1] == "2":
            cmd = f"MD{arg[0]}C;"           # USB -> PKT-U: l'audio dell'interfaccia entra dal retro
        if self.usb_pkt and nome == "MD" and len(arg) <= 1:
            r = radio.domanda(cmd)
            return re.sub(r"^(MD\d)C;$", r"\g<1>2;", r or "")   # al programma risulta USB
        if len(cmd) <= 4 or (nome in ("MD", "RM", "SM", "AG", "RG", "SQ", "NB", "NR", "NA", "PA",
                                       "RA", "GT", "BP", "SH", "IS", "VS", "FR", "FT")
                             and len(arg) <= 1):
            return radio.domanda(cmd)       # domanda: risposta della radio vera
        radio.invia(cmd)                    # impostazione: alla radio, senza risposta
        return ""

    def run(self):
        try:
            self.ser = serial.Serial(port=self.porta, baudrate=4800, bytesize=serial.EIGHTBITS,
                                     parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_TWO,
                                     timeout=0.1)
        except (serial.SerialException, ValueError, OSError) as e:
            self.q.put(("vcom_err", (self, str(e))))
            return
        self.q.put(("vcom_ok", self))
        buf = b""
        try:
            while not self.stop_evt.is_set():
                d = self.ser.read(256)
                if not d:
                    continue
                buf += d
                while b";" in buf:
                    pezzo, buf = buf.split(b";", 1)
                    cmd = pezzo.decode("ascii", "replace").strip() + ";"
                    risposta = self.gestisci(cmd)
                    self.n_comandi += 1
                    self.ultimi.append(f"{cmd}->{risposta or '(niente)'}")
                    if risposta:
                        self.ser.write(risposta.encode("ascii"))
                if len(buf) > 512:
                    buf = b""
        except (serial.SerialException, OSError) as e:
            if not self.stop_evt.is_set():
                self.q.put(("vcom_err", (self, str(e))))
        finally:
            try:
                self.ser.close()
            except Exception:
                pass


# ------------------------------------------- sincronizzazione con SDR++ ---
# SDR++ ha un modulo "Rigctl Server": questo programma vi si collega come client,
# gli manda la frequenza della radio e legge quella di SDR++ quando clicchi un segnale.

SDRPP_MODI = {"USB": "USB", "LSB": "LSB", "CW": "CW", "CW-R": "CW", "AM": "AM", "FM": "FM",
              "FM-N": "FM", "PKT-FM": "FM", "PKT-U": "USB", "PKT-L": "LSB",
              "RTTY-U": "USB", "RTTY-L": "LSB"}


class SdrppSync(threading.Thread):
    def __init__(self, host, porta, out_q):
        super().__init__(daemon=True)
        self.host, self.porta, self.q = host, porta, out_q
        self.target = None          # (hz, modo) della radio, scritto dal thread principale
        self.stop_evt = threading.Event()
        self.sock = self.fh = None
        self.connesso = False

    def stop(self):
        self.stop_evt.set()
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass

    def _cmd(self, testo):
        self.sock.sendall((testo + "\n").encode("ascii"))
        riga = self.fh.readline()
        if not riga:
            raise OSError("SDR++ ha chiuso la connessione")
        return riga.strip()

    def _leggi_f(self):
        try:
            return int(float(self._cmd("f")))
        except ValueError:
            return None

    def run(self):
        try:
            self.sock = socket.create_connection((self.host, self.porta), timeout=3)
            self.sock.settimeout(3)
            self.fh = self.sock.makefile("r", encoding="ascii", newline="\n")
            self.connesso = True
            self.q.put(("sdrpp_ok", self))
            inviato_hz = inviato_modo = base = None
            avvisato = False
            ignora_hz, ignora_fino = None, 0.0
            while not self.stop_evt.is_set():
                t = self.target
                attesa = t and t[0] == ignora_hz and time.time() < ignora_fino
                if t and t[0] and t[0] != inviato_hz and not attesa:   # radio -> SDR++
                    r = self._cmd(f"F {int(t[0])}")
                    inviato_hz = t[0]
                    base = self._leggi_f()
                    if r != "RPRT 0":
                        self.q.put(("sdrpp_avviso", (self, f"SDR++ ha risposto {r} al cambio di frequenza")))
                    elif base is not None and abs(base - t[0]) > 2000 and not avvisato:
                        avvisato = True
                        self.q.put(("sdrpp_avviso", (self, "SDR++ non segue la radio: nel suo modulo "
                                    "Rigctl Server scegli il VFO \"Radio\" e spunta \"Tuning\".")))
                if t and t[1] and t[1] != inviato_modo:
                    if t[1] in SDRPP_MODI:
                        self._cmd(f"M {SDRPP_MODI[t[1]]} 0")
                    inviato_modo = t[1]
                f = self._leggi_f()                              # SDR++ -> radio
                if f is not None:
                    if base is None:
                        base = f
                    elif f != base:                              # spostato a mano in SDR++
                        # finché la radio non lo segue, non rimandare a SDR++ la frequenza vecchia
                        ignora_hz, ignora_fino = (t[0] if t else None), time.time() + 2.0
                        base = inviato_hz = f
                        self.q.put(("sdrpp_freq", (self, f)))
                self.stop_evt.wait(0.25)
        except OSError as e:
            if not self.stop_evt.is_set():
                self.q.put(("sdrpp_err", (self, str(e))))
        finally:
            try:
                if self.sock:
                    self.sock.close()
            except OSError:
                pass
            self.connesso = False
            self.q.put(("sdrpp_chiuso", self))


# ------------------------------------------------------- paesi (cty.dat) ---

class Cty:
    """Associa un nominativo al paese tramite cty.dat (prefisso più lungo)."""

    _ANNOT = re.compile(r"\(.*?\)|\[.*?\]|<.*?>|\{.*?\}|~.*?~")

    def __init__(self, testo):
        self.prefissi, self.esatti = {}, {}
        self.coord = {}                         # paese -> (lat, lon) del centro
        for blocco in testo.split(";"):
            campi = blocco.strip().split(":", 8)
            if len(campi) < 9:
                continue
            nome = campi[0].strip()
            try:                                # in cty.dat la longitudine è positiva a OVEST
                self.coord[nome] = (float(campi[4]), -float(campi[5]))
            except ValueError:
                pass
            for voce in campi[8].replace("\n", " ").split(","):
                voce = self._ANNOT.sub("", voce).strip()
                if not voce:
                    continue
                if voce.startswith("="):
                    self.esatti[voce[1:]] = nome
                else:
                    self.prefissi[voce] = nome

    @classmethod
    def da_file(cls, path):
        if path.lower().endswith(".zip"):           # lo zip di country-files.com
            import zipfile
            with zipfile.ZipFile(path) as z:
                nomi = [n for n in z.namelist() if os.path.basename(n).lower() == "cty.dat"]
                if not nomi:
                    raise OSError(f"nello zip non c'è cty.dat: {path}")
                return cls(z.read(nomi[0]).decode("latin-1"))
        with open(path, encoding="latin-1") as f:
            return cls(f.read())

    def cerca(self, call):
        call = call.upper().strip()
        if "/" in call:
            a, b = call.split("/", 1)
            if len(b) <= 1 or b in ("QRP", "MM", "AM"):
                call = a
            elif len(a) < len(b):
                call = a
            else:
                call = b
        if call in self.esatti:
            return self.esatti[call]
        for n in range(len(call), 0, -1):
            if call[:n] in self.prefissi:
                return self.prefissi[call[:n]]
        return ""


def trova_cty(cartella):
    """Il file dei paesi nella cartella: cty.dat, ma anche cty.dat.txt, CTY.DAT, cty (1).dat,
    lo zip scaricato... (Windows nasconde le estensioni e i browser rinominano i doppioni)."""
    try:
        nomi = os.listdir(cartella)
    except OSError:
        return None
    esatto = [n for n in nomi if n.lower() == "cty.dat"]
    simili = sorted(n for n in nomi if n.lower().startswith("cty") and
                    (".dat" in n.lower()) and not n.lower().endswith(".zip"))
    zip_ = sorted(n for n in nomi if n.lower().startswith(("cty", "big")) and
                  n.lower().endswith(".zip"))
    for n in esatto + simili + zip_:
        return os.path.join(cartella, n)
    return None


def griglia_latlon(grid):
    """Centro di un locatore Maidenhead (4 o 6 caratteri) -> (lat, lon), o None."""
    g = (grid or "").strip().upper()
    if len(g) < 4 or not (g[0] in "ABCDEFGHIJKLMNOPQR" and g[1] in "ABCDEFGHIJKLMNOPQR"
                          and g[2].isdigit() and g[3].isdigit()):
        return None
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    if len(g) >= 6 and g[4] in "ABCDEFGHIJKLMNOPQRSTUVWX" and g[5] in "ABCDEFGHIJKLMNOPQRSTUVWX":
        lon += (ord(g[4]) - 65) * (2 / 24) + 1 / 24
        lat += (ord(g[5]) - 65) * (1 / 24) + 0.5 / 24
    else:
        lon, lat = lon + 1, lat + 0.5
    return lat, lon


MAPPA_HTML = r"""<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8"><title>Mappa QSO</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
 html,body{margin:0;height:100%;background:#0a0a0a;color:#ddd;font:13px system-ui,sans-serif}
 #barra{position:absolute;z-index:1000;top:8px;left:50px;background:#0a0a0aee;border:1px solid #1f3a2a;
   padding:6px 10px;border-radius:6px;color:#00e676}
 #barra select{background:#0a0a0a;color:#00e676;border:1px solid #1f3a2a}
 #mappa{position:absolute;inset:0}
 .leaflet-popup-content{font:12px system-ui,sans-serif}
</style></head><body>
<div id="mappa"></div>
<div id="barra">QSO: <b id="n"></b> &nbsp; Paesi: <b id="p"></b> &nbsp;
 Banda: <select id="banda"></select> &nbsp; <label><input type="checkbox" id="linee" checked> linee</label></div>
<script>
const DATI = __DATI__;
const mappa = L.map('mappa', {worldCopyJump: true}).setView([30, 10], 2);
L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png',
  {attribution: '&copy; OpenStreetMap &copy; CARTO', maxZoom: 12}).addTo(mappa);
const strato = L.layerGroup().addTo(mappa);
const sel = document.getElementById('banda');
['Tutte', ...DATI.bande].forEach(b => sel.add(new Option(b, b)));
function colore(n){ return n >= 10 ? '#ff3b2f' : n >= 3 ? '#ffb000' : '#00e676'; }
function disegna(){
  strato.clearLayers();
  const b = sel.value, linee = document.getElementById('linee').checked;
  let nq = 0; const paesi = new Set();
  const casa = DATI.casa;
  if (casa) L.circleMarker(casa, {radius: 7, color: '#ffffff', fillColor: '#3fa9ff', fillOpacity: 1})
             .bindPopup('<b>' + DATI.call + '</b>').addTo(strato);
  for (const p of DATI.punti){
    const q = p.qso.filter(x => b === 'Tutte' || x.banda === b);
    if (!q.length) continue;
    nq += q.length; paesi.add(p.paese);
    if (casa && linee) L.polyline([casa, [p.lat, p.lon]], {color: colore(q.length), weight: 1, opacity: .35}).addTo(strato);
    const righe = q.slice(0, 40).map(x => x.call + ' &nbsp;' + x.banda + ' ' + x.modo + ' &nbsp;<span style="color:#888">' + x.data + '</span>').join('<br>');
    L.circleMarker([p.lat, p.lon], {radius: Math.min(4 + Math.sqrt(q.length) * 2, 16), color: colore(q.length),
      fillColor: colore(q.length), fillOpacity: .6, weight: 1})
      .bindPopup('<b>' + p.nome + '</b> (' + q.length + ' QSO)<br>' + righe + (q.length > 40 ? '<br>...' : ''))
      .addTo(strato);
  }
  document.getElementById('n').textContent = nq;
  document.getElementById('p').textContent = paesi.size;
}
sel.onchange = disegna; document.getElementById('linee').onchange = disegna; disegna();
</script></body></html>
"""


def dati_mappa(log, cty, mio_call=""):
    """Raggruppa i QSO del log per punto (locatore se c'è, altrimenti centro del paese)."""
    punti, bande = {}, set()
    for ts, call, banda, modo, paese, grid in log.db.execute(
            "SELECT ts, call, band, mode, paese, grid FROM qso ORDER BY ts DESC"):
        pos, nome = griglia_latlon(grid), None
        if pos:
            nome = f"{grid.upper()[:6]}  {paese or ''}".strip()
        elif cty:
            paese = paese or cty.cerca(call)
            pos = cty.coord.get(paese)
            nome = paese
        if not pos:
            continue
        chiave = (round(pos[0], 2), round(pos[1], 2))
        p = punti.setdefault(chiave, {"lat": pos[0], "lon": pos[1], "nome": nome,
                                      "paese": paese or nome, "qso": []})
        p["qso"].append({"call": call, "banda": banda, "modo": modo, "data": (ts or "")[:10]})
        if banda and banda != "?":
            bande.add(banda)
    casa = None
    if cty and mio_call:
        casa = cty.coord.get(cty.cerca(mio_call))
    ordine = list(BANDE)
    return {"punti": list(punti.values()), "casa": list(casa) if casa else None,
            "call": mio_call, "bande": sorted(bande, key=lambda b: ordine.index(b) if b in ordine else 99)}


def scrivi_mappa(path, dati):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(MAPPA_HTML.replace("__DATI__", json.dumps(dati, ensure_ascii=False)))


# ------------------------------------------------------- mappa del mondo ---
# Contorni delle terre (Natural Earth 1:110m, pubblico dominio): scaricati una volta
# e salvati accanto al programma. Senza, la mappa ha solo la griglia.
TERRE_FILE = "ne_110m_land.geojson"
TERRE_URL = [
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_110m_land.geojson",
    "https://cdn.jsdelivr.net/gh/nvkelso/natural-earth-vector@master/geojson/ne_110m_land.geojson",
]


def leggi_terre(testo):
    """GeoJSON -> lista di anelli [(lon, lat), ...] (solo il contorno esterno, semplificato)."""
    dati = json.loads(testo)
    anelli = []

    def aggiungi(anello):
        punti, ult = [], None
        for lon, lat, *_ in anello:
            if ult is None or abs(lon - ult[0]) + abs(lat - ult[1]) >= 0.4:
                punti.append((lon, lat))
                ult = (lon, lat)
        if len(punti) >= 3:
            anelli.append(punti)

    for f in dati.get("features", []):
        g = f.get("geometry") or {}
        if g.get("type") == "Polygon":
            aggiungi(g["coordinates"][0])
        elif g.get("type") == "MultiPolygon":
            for poli in g["coordinates"]:
                aggiungi(poli[0])
    return anelli


def scarica_terre(path):
    """Scarica i contorni delle terre (una volta sola). Ritorna il testo o solleva OSError."""
    import urllib.request
    ultimo = None
    for url in TERRE_URL:
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                testo = r.read().decode("utf-8")
            leggi_terre(testo)                      # controlla che sia valido prima di salvarlo
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(testo)
            return testo
        except (OSError, ValueError) as e:
            ultimo = e
    raise OSError(f"contorni delle terre non scaricati: {ultimo}")


def terminatore(adesso=None):
    """(lon_sole, decl) e la funzione lat(lon) della linea giorno/notte."""
    t = adesso or datetime.datetime.now(datetime.timezone.utc)
    giorno = t.timetuple().tm_yday
    ore = t.hour + t.minute / 60 + t.second / 3600
    decl = -23.44 * math.cos(math.radians(360 / 365 * (giorno + 10)))
    b = math.radians(360 / 365 * (giorno - 81))
    eq_tempo = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)   # minuti
    lon_sole = -15 * (ore - 12 + eq_tempo / 60)
    td = math.tan(math.radians(decl if abs(decl) > 0.1 else 0.1))

    def lat(lon):
        return math.degrees(math.atan(-math.cos(math.radians(lon - lon_sole)) / td))
    return lon_sole, decl, lat


class MappaMondo:
    """Mappa equirettangolare su un Canvas: terre, giorno/notte, QSO, spot e la tua stazione."""

    def __init__(self, cv, w, h, etichette=True):
        self.cv, self.w, self.h, self.etichette = cv, w, h, etichette
        self.terre = []
        self.punti_spot = []                # (x, y, spot) per click e mouse
        self.punti_qso = []                 # (x, y, raggio, punto) per il mouse

    def xy(self, lat, lon):
        return (lon + 180) / 360 * self.w, (90 - lat) / 180 * self.h

    def disegna(self, qso, casa, spot):
        cv, w, h = self.cv, self.w, self.h
        cv.delete("all")
        cv.create_rectangle(0, 0, w, h, fill="#020608", outline="")
        for lon in range(-180, 181, 30):                        # griglia
            x, _ = self.xy(0, lon)
            cv.create_line(x, 0, x, h, fill="#0c1a14")
        for lat in range(-60, 61, 30):
            _, y = self.xy(lat, 0)
            cv.create_line(0, y, w, y, fill="#163024" if lat == 0 else "#0c1a14")
        for anello in self.terre:                               # terre
            pts = []
            for lon, lat in anello:
                pts += self.xy(lat, lon)
            cv.create_polygon(*pts, fill="#0e2a1c", outline="#1f5a3a")
        if not self.terre:
            cv.create_text(w / 2, h - 10, text="(contorni delle terre non ancora scaricati)",
                           fill="#2f6a4a", font=("TkDefaultFont", 7))
        _ls, decl, lat_t = terminatore()                        # notte
        pts = []
        for lon in range(-180, 181, 3):
            pts += self.xy(lat_t(lon), lon)
        polo = -90 if decl > 0 else 90                          # la notte sta dal polo al buio
        pts += self.xy(polo, 180) + self.xy(polo, -180)
        cv.create_polygon(*pts, fill="#000000", stipple="gray50", outline="")
        lon_s, decl_s, _ = terminatore()
        xs, ys = self.xy(decl_s, ((lon_s + 180) % 360) - 180)   # il sole
        cv.create_oval(xs - 4, ys - 4, xs + 4, ys + 4, fill="#ffd34d", outline="")
        self.punti_qso = []
        for p in qso:                                           # QSO fatti
            x, y = self.xy(p["lat"], p["lon"])
            n = len(p["qso"])
            col = "#ff3b2f" if n >= 10 else "#ffb000" if n >= 3 else "#00e676"
            r = min(2 + math.sqrt(n), 7)
            cv.create_oval(x - r, y - r, x + r, y + r, fill=col, outline="", tags="qso")
            self.punti_qso.append((x, y, r, p))
        self.punti_spot = []
        for sp, stato, lat, lon in spot:                        # spot della banda
            x, y = self.xy(lat, lon)
            col = SPOT_COLORE.get(stato, TASTO_TESTO)        # verde = come nella lista
            cv.create_polygon(x, y - 6, x - 5, y + 4, x + 5, y + 4, fill=col, outline="#000000")
            if self.etichette:
                cv.create_text(x + 6, y - 2, text=sp[2], anchor="w", fill=col,
                               font=("TkDefaultFont", 7))
            self.punti_spot.append((x, y, sp))
        if casa:                                                # la tua stazione
            xc, yc = self.xy(*casa)
            cv.create_oval(xc - 5, yc - 5, xc + 5, yc + 5, fill="#3fa9ff", outline="#ffffff")
        cv.create_text(6, h - 4, anchor="sw", fill="#2f8a5a", font=("TkDefaultFont", 7),
                       text="cerchi = QSO   triangoli = spot (doppio click = sintonia)   ombra = notte")

    def qso_vicino(self, x, y):
        meglio = None
        for xq, yq, r, p in self.punti_qso:
            d = (xq - x) ** 2 + (yq - y) ** 2
            if d <= (r + 5) ** 2 and (meglio is None or d < meglio[0]):
                meglio = (d, p)
        return meglio[1] if meglio else None

    def suggerimento(self, x, y, righe):
        """Riquadro con il testo vicino al mouse (dentro la mappa)."""
        cv = self.cv
        cv.delete("tip")
        if not righe:
            return
        it = cv.create_text(0, 0, text="\n".join(righe), anchor="nw", fill="#e8ffe8",
                            font=("TkDefaultFont", 8), tags="tip")
        x0, y0, x1, y1 = cv.bbox(it)
        larg, alt = x1 - x0 + 10, y1 - y0 + 8
        tx = x + 14 if x + 14 + larg < self.w else x - 14 - larg
        ty = min(max(y - alt / 2, 2), self.h - alt - 2)
        cv.coords(it, tx + 5, ty + 4)
        sfondo = cv.create_rectangle(tx, ty, tx + larg, ty + alt, fill="#06140c",
                                     outline=TASTO_TESTO, tags="tip")
        cv.tag_lower(sfondo, it)

    def spot_vicino(self, x, y, raggio=9):
        meglio = None
        for xs, ys, sp in self.punti_spot:
            d = (xs - x) ** 2 + (ys - y) ** 2
            if d <= raggio ** 2 and (meglio is None or d < meglio[0]):
                meglio = (d, sp)
        return meglio[1] if meglio else None


# ------------------------------------------------------------------- log ---

# Modi del Frequency Manager di SDR++ (indice nel suo elenco)
SDRPP_FM_MODI = {"NFM": 0, "WFM": 1, "AM": 2, "DSB": 3, "USB": 4, "CW": 5, "LSB": 6, "RAW": 7}


def scrivi_spot_sdrpp(path, spots):
    """File JSON per 'Import' del Frequency Manager di SDR++: {"bookmarks": {nome: {...}}}.
    Gli spot più recenti vincono; un nominativo compare una sola volta per frequenza."""
    segnalibri = {}
    for _ora, khz, dx, comm, _sp in reversed(spots):           # dal più recente
        c = comm.upper()
        if "CW" in c:
            modo, banda = "CW", 500
        elif any(p in c for p in PAROLE_DIGI):
            modo, banda = "USB", 3000
        else:
            modo, banda = ("LSB" if khz < 10000 else "USB"), 2700
        nome = f"{dx} {khz:.1f}"
        if nome not in segnalibri:
            segnalibri[nome] = {"frequency": round(khz * 1000), "bandwidth": banda,
                                "mode": SDRPP_FM_MODI[modo]}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"bookmarks": segnalibri}, fh, indent=1)
    return len(segnalibri)


class Log:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS qso (id INTEGER PRIMARY KEY, ts TEXT, "
            "call TEXT, freq_khz REAL, band TEXT, mode TEXT, rst_s TEXT, "
            "rst_r TEXT, nome TEXT, commento TEXT, paese TEXT)"
        )
        colonne = {r[1] for r in self.db.execute("PRAGMA table_info(qso)")}
        if "grid" not in colonne:                   # locatore (es. da WSJT-X), per la mappa
            self.db.execute("ALTER TABLE qso ADD COLUMN grid TEXT DEFAULT ''")
        self.db.commit()
        self.call_banda, self.paesi, self.paese_banda = set(), set(), set()
        for call, banda, paese in self.db.execute("SELECT call, band, paese FROM qso"):
            self._indicizza(call, banda, paese)

    def _indicizza(self, call, banda, paese):
        self.call_banda.add((call, banda))
        if paese:
            self.paesi.add(paese)
            self.paese_banda.add((paese, banda))

    def aggiungi(self, q):
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        banda = banda_di(q["khz"])
        self.db.execute(
            "INSERT INTO qso (ts, call, freq_khz, band, mode, rst_s, rst_r, nome, "
            "commento, paese) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, q["call"], q["khz"], banda, q["mode"], q["rst_s"], q["rst_r"],
             q["nome"], q["commento"], q["paese"]),
        )
        self.db.commit()
        self._indicizza(q["call"], banda, q["paese"])

    def completa_paesi(self, cty):
        """Assegna il paese ai QSO salvati senza (es. prima di avere cty.dat)."""
        righe = self.db.execute(
            "SELECT id, call, band FROM qso WHERE paese IS NULL OR paese = ''").fetchall()
        n = 0
        for qid, call, banda in righe:
            paese = cty.cerca(call)
            if paese:
                self.db.execute("UPDATE qso SET paese = ? WHERE id = ?", (paese, qid))
                self._indicizza(call, banda, paese)
                n += 1
        self.db.commit()
        return n

    def tabella_paesi(self):
        """{paese: {banda: numero QSO}} per la scheda Paesi."""
        tab = {}
        for paese, banda, n in self.db.execute(
                "SELECT paese, band, COUNT(*) FROM qso WHERE paese != '' "
                "GROUP BY paese, band"):
            tab.setdefault(paese, {})[banda] = n
        return tab

    def ultimi(self, limite=500):
        return self.db.execute(
            "SELECT ts, call, freq_khz, mode, rst_s, rst_r, paese, nome FROM qso "
            "ORDER BY id DESC LIMIT ?", (limite,)
        ).fetchall()

    def stato(self, call, banda, paese):
        """Tag di colorazione per uno spot."""
        if (call, banda) in self.call_banda:
            return "lavorato"
        if paese:
            if paese not in self.paesi:
                return "nuovo_paese"
            if (paese, banda) not in self.paese_banda:
                return "nuova_banda"
        return ""

    def importa_adif(self, path, cty=None):
        """Legge un file ADIF (WSJT-X, altri log). Ritorna (importati, già presenti, scartati)."""
        with open(path, encoding="utf-8", errors="replace") as f:
            testo = f.read()
        fine_testa = re.search(r"<eoh>", testo, re.I)
        if fine_testa:
            testo = testo[fine_testa.end():]
        presenti = {(c.upper(), t[:16], b) for c, t, b in
                    self.db.execute("SELECT call, ts, band FROM qso")}
        nuovi, doppi, scarti = 0, 0, 0
        for rec in re.split(r"<eor>", testo, flags=re.I):
            campi, i = {}, 0
            for m in re.finditer(r"<(\w+):(\d+)(?::\w)?>", rec):
                if m.start() < i:
                    continue
                n = int(m.group(2))
                campi[m.group(1).upper()] = rec[m.end():m.end() + n].strip()
                i = m.end() + n
            call = campi.get("CALL", "").upper()
            if not call:
                if campi:
                    scarti += 1
                continue
            try:
                khz = float(campi.get("FREQ", "") or 0) * 1000
            except ValueError:
                khz = 0.0
            banda = campi.get("BAND", "").lower()
            if not khz and banda in BANDE:          # solo la banda: metti il centro
                a, b = BANDE[banda]
                khz = (a + b) / 2
            banda = banda_di(khz) if khz else (banda if banda in BANDE else "?")
            d, t = campi.get("QSO_DATE", ""), (campi.get("TIME_ON", "") + "000000")[:6]
            ts = (f"{d[:4]}-{d[4:6]}-{d[6:8]} {t[:2]}:{t[2:4]}:{t[4:6]}" if len(d) == 8
                  else datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            if (call, ts[:16], banda) in presenti:
                doppi += 1
                continue
            modo = campi.get("SUBMODE") or campi.get("MODE", "")
            modo = modo.upper()
            paese = cty.cerca(call) if cty else ""
            self.db.execute(
                "INSERT INTO qso (ts, call, freq_khz, band, mode, rst_s, rst_r, nome, "
                "commento, paese, grid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ts, call, khz, banda, modo, campi.get("RST_SENT", ""),
                 campi.get("RST_RCVD", ""), campi.get("NAME", ""),
                 campi.get("COMMENT", ""), paese, campi.get("GRIDSQUARE", "").upper()))
            self._indicizza(call, banda, paese)
            presenti.add((call, ts[:16], banda))
            nuovi += 1
        self.db.commit()
        return nuovi, doppi, scarti

    def esporta_adif(self, path):
        def tag(nome, valore):
            v = str(valore)
            return f"<{nome}:{len(v)}>{v} " if v else ""

        righe = ["Esportato da ft2000d_gui <EOH>\n"]
        q = ("SELECT ts, call, freq_khz, band, mode, rst_s, rst_r, nome, commento "
             "FROM qso ORDER BY id")
        for ts, call, khz, banda, modo, rs, rr, nome, comm in self.db.execute(q):
            data, ora = ts.split(" ")
            if modo in ("LSB", "USB"):
                mode_adif, sub = "SSB", modo
            else:
                mode_adif, sub = ADIF_MODO.get(modo, modo), ""
            if banda == "?":        # banda sconosciuta: meglio omettere il campo
                banda = ""
            righe.append(
                tag("CALL", call) + tag("QSO_DATE", data.replace("-", ""))
                + tag("TIME_ON", ora.replace(":", "")) + tag("BAND", banda)
                + tag("FREQ", f"{khz / 1000:.6f}") + tag("MODE", mode_adif)
                + tag("SUBMODE", sub) + tag("RST_SENT", rs) + tag("RST_RCVD", rr)
                + tag("NAME", nome) + tag("COMMENT", comm) + "<EOR>\n"
            )
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(righe)
        return len(righe) - 1


# -------------------------------------------------------------- waterfall ---

WF_W, WF_H, WF_SCALA = 780, 260, 16   # pixel: larghezza, altezza, riga etichette
WF_PITCH = 1500                       # Hz a cui il doppio click porta il segnale


def _costruisci_lut():
    """Tavola colori 256 livelli: nero, blu, ciano, giallo, rosso."""
    stops = [(0.0, (0, 0, 0)), (0.25, (0, 0, 160)), (0.5, (0, 180, 220)),
             (0.75, (240, 220, 0)), (1.0, (255, 40, 0))]
    x = np.linspace(0, 1, 256)
    lut = np.zeros((256, 3), np.uint8)
    for c in range(3):
        lut[:, c] = np.interp(x, [t for t, _ in stops], [rgb[c] for _, rgb in stops])
    return lut


LUT = _costruisci_lut() if NP_OK else None


def audio_input_devices():
    if not AUDIO_OK:
        return []
    try:
        return [f"{i}: {d['name']}" for i, d in enumerate(sd.query_devices())
                if d["max_input_channels"] > 0]
    except Exception:
        return []


def riga_waterfall(buf, finestra, freq, fmax, larghezza):
    """Livello in dB per ogni pixel, da 0 a fmax Hz, dall'ultimo blocco audio."""
    spec = np.abs(np.fft.rfft(buf * finestra)) / len(buf)
    db = 20 * np.log10(spec + 1e-12)
    return np.interp(np.linspace(0, fmax, larghezza), freq, db)


def colora(row_db, lo, rng):
    liv = np.clip((row_db - lo) / rng, 0.0, 1.0)
    return LUT[(liv * 255).astype(np.uint8)]


def passo_tacche(campo_khz):
    """Distanza fra le tacche dell'asse kHz, per averne al massimo una decina."""
    return next((t for t in (1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000)
                 if campo_khz / t <= 10), 2000)


# ----------------------------------------------------- panadapter (SDR) ---
# Legge un RTL-SDR tramite rtl_tcp (programma dei driver RTL-SDR, porta 1234).

PA_W, PA_TOP, PA_SPEC, PA_SCALA, PA_WF = 780, 28, 120, 16, 180   # pixel
PA_N, PA_MEDIE = 8192, 4        # punti FFT e FFT mediate per riga
TUNER_RTL = {1: "E4000", 2: "FC0012", 3: "FC0013", 4: "FC2580", 5: "R820T", 6: "R828D"}
# comandi rtl_tcp: 1 byte codice + 4 byte valore (big endian)
RTL_FREQ, RTL_RATE, RTL_GAIN_MODO, RTL_GAIN, RTL_PPM, RTL_AGC, RTL_DIRECT = 1, 2, 3, 4, 5, 8, 9


def pa_spettro(raw, centro_rf, sr, f_lo, f_hi, larghezza, inverti=False):
    """IQ alternati (il primo è I) -> dB per pixel da f_lo a f_hi (Hz RF).
    uint8 = byte di rtl_tcp (centrati su 127.5), float = campioni audio del FUNcube."""
    k = len(raw) // (2 * PA_N)
    if k == 0:
        return None
    iq = raw[: k * 2 * PA_N].astype(np.float32)
    if raw.dtype == np.uint8:
        iq -= 127.5
    else:
        iq *= 128.0                 # stessa scala in dB dell'RTL-SDR
    c = (iq[0::2] + 1j * iq[1::2]).reshape(k, PA_N)
    if inverti:
        c = np.conj(c)
    pot = np.mean(np.abs(np.fft.fft(c * np.hanning(PA_N), axis=1)) ** 2, axis=0)
    db = 10 * np.log10(np.fft.fftshift(pot) / PA_N ** 2 + 1e-12)
    freq = centro_rf + np.fft.fftshift(np.fft.fftfreq(PA_N, 1 / sr))
    if (f_hi - f_lo) / larghezza > sr / PA_N:      # più bin per pixel: tieni il massimo
        idx = np.clip(np.searchsorted(freq, np.linspace(f_lo, f_hi, larghezza + 1)), 0, PA_N - 1)
        fine = max(int(idx[-1]), int(idx[-2]) + 1)
        return np.maximum.reduceat(db[:fine], np.minimum(idx[:-1], fine - 1))
    centri = f_lo + (np.arange(larghezza) + 0.5) * (f_hi - f_lo) / larghezza
    return np.interp(centri, freq, db)


PA_LARGO_SPAN = 0.80     # banda larga: frazione del campionamento mostrata
PA_LARGO_DC = 0.05       # ...e il DC spostato di tanto dal centro (fuori dalla frequenza radio)
PA_DC_HZ = 1200          # mezza larghezza della zona attorno al DC che viene coperta


def copri_dc(riga, dc_hz, f_lo, f_hi, mezza=PA_DC_HZ):
    """Sostituisce la riga falsa del DC con una retta tra i punti ai lati."""
    n = len(riga)
    mezza = max(mezza, 1.5 * (f_hi - f_lo) / n)     # almeno un pixel e mezzo per lato
    a = int(math.floor((dc_hz - mezza - f_lo) / (f_hi - f_lo) * (n - 1)))
    b = int(math.ceil((dc_hz + mezza - f_lo) / (f_hi - f_lo) * (n - 1)))
    if b < 0 or a > n - 1:
        return riga
    riga = np.array(riga, dtype=float)
    a, b = max(a, 1), min(b, n - 2)
    if a <= b:
        riga[a:b + 1] = np.linspace(riga[a - 1], riga[b + 1], b - a + 1)
    return riga


PA_BANDA_PASSANTE = {"USB": (0, 2700), "PKT-U": (0, 2700), "RTTY-U": (0, 2700), "LSB": (-2700, 0),
                     "PKT-L": (-2700, 0), "RTTY-L": (-2700, 0), "CW": (-250, 250),
                     "CW-R": (-250, 250), "AM": (-3000, 3000), "FM": (-6000, 6000)}
def colora_tag_cluster(tree):
    """Spot su fondo nero: verde normale, rosso paese nuovo, giallo nuovo in banda, grigio lavorato."""
    tree.tag_configure("nuovo_paese", background="#2a0606", foreground="#ff6060")
    tree.tag_configure("nuova_banda", background="#2a2306", foreground="#ffe066")
    tree.tag_configure("lavorato", foreground="#4f7a5f")


MAPPA_W, MAPPA_H = 1000, 500       # scheda Mappa
MINI_W, MINI_H = 680, 340          # mappa di fianco agli spot, alta quanto lo spettro
SPOT_ETA = {"10 min": 10, "15 min": 15, "30 min": 30, "60 min": 60, "tutti": None}
SPOT_COLORE = {"nuovo_paese": "#ff6060", "nuova_banda": "#ffe066", "lavorato": "#8a8a8a"}


def porta_occupata(porta):
    """True se su questo PC qualcosa è già in ascolto su quella porta (es. rtl_tcp avviato a mano)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":     # Linux/Mac: ignora le connessioni appena chiuse (TIME_WAIT);
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # su Windows "ruberebbe" la porta
        s.bind(("127.0.0.1", porta))
        return False
    except OSError:
        return True
    finally:
        s.close()


class RtlTcpProcesso:
    """Avvia rtl_tcp.exe senza finestra e ne raccoglie i messaggi (errori compresi)."""

    def __init__(self, exe, host, porta, out_q):
        self.righe = collections.deque(maxlen=20)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.p = subprocess.Popen([exe, "-a", host, "-p", str(porta)],
                                  cwd=os.path.dirname(exe) or None, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  creationflags=flags)
        threading.Thread(target=self._leggi, args=(out_q,), daemon=True).start()

    def _leggi(self, q):
        for grezza in iter(self.p.stdout.readline, b""):
            riga = grezza.decode("latin-1", "replace").strip()
            if riga:
                self.righe.append(riga)
                q.put(("sdr_log", (self, riga)))

    def vivo(self):
        return self.p.poll() is None

    def ultime(self, n=3):
        return "  |  ".join(reversed(list(self.righe)[-n:])) or "nessun messaggio"   # il più recente per primo

    def ferma(self):
        if self.vivo():
            self.p.terminate()
            try:
                self.p.wait(2)
            except subprocess.TimeoutExpired:
                self.p.kill()


class RtlTcpClient(threading.Thread):
    """Riceve il flusso IQ da rtl_tcp e tiene in memoria solo gli ultimi campioni."""

    def __init__(self, host, porta, out_q, processo=None, attesa=0.0):
        super().__init__(daemon=True)
        self.host, self.porta, self.q = host, porta, out_q
        self.processo, self.attesa = processo, attesa      # rtl_tcp avviato da noi
        self.dati_ok = False        # ha ricevuto dati (cioè funzionava prima dell'errore)
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.buf = np.zeros(2 * PA_N * PA_MEDIE, np.uint8)
        self.tot = 0                # byte ricevuti: serve a non scambiare I con Q
        self.sock = None

    def comando(self, codice, valore):
        try:
            self.sock.sendall(struct.pack(">BI", codice, int(valore) & 0xFFFFFFFF))
        except (OSError, AttributeError):
            pass

    def campioni(self):
        with self.lock:
            b, tot = self.buf.copy(), self.tot
        if tot < len(b):
            return None
        if tot % 2:                 # il primo byte in memoria è una Q: saltalo
            b = b[1:]
        return b[: len(b) // 2 * 2]

    def stop(self):
        self.stop_evt.set()
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass

    def _collega(self):
        """Si collega; se rtl_tcp l'abbiamo appena avviato noi, aspetta che sia pronto."""
        fine = time.time() + self.attesa
        while True:
            try:
                return socket.create_connection((self.host, self.porta), timeout=5)
            except OSError:
                if self.stop_evt.is_set():
                    raise
                if self.processo and not self.processo.vivo():
                    time.sleep(0.3)                 # lascia arrivare gli ultimi messaggi
                    raise OSError(f"rtl_tcp si è fermato: {self.processo.ultime()}")
                if time.time() >= fine:
                    raise
                time.sleep(0.4)

    def run(self):
        try:
            self.sock = self._collega()
            testa = b""
            while len(testa) < 12:
                d = self.sock.recv(12 - len(testa))
                if not d:
                    raise OSError("connessione chiusa dal server")
                testa += d
            if testa[:4] != b"RTL0":
                raise OSError("il server non è rtl_tcp")
            tuner = struct.unpack(">I", testa[4:8])[0]
            self.q.put(("sdr_ok", (self, TUNER_RTL.get(tuner, f"tipo {tuner}"))))
            self.sock.settimeout(1.0)
            nb = len(self.buf)
            while not self.stop_evt.is_set():
                try:
                    d = self.sock.recv(65536)
                except socket.timeout:
                    continue
                if not d:                    # chiusura "pulita": stesso trattamento di un errore
                    raise OSError("rtl_tcp ha chiuso la connessione")
                a = np.frombuffer(d, np.uint8)
                self.dati_ok = True
                with self.lock:
                    if len(a) >= nb:
                        self.buf[:] = a[-nb:]
                    else:
                        self.buf[:-len(a)] = self.buf[len(a):]
                        self.buf[-len(a):] = a
                    self.tot += len(a)
        except OSError as e:
            if not self.stop_evt.is_set():
                msg = str(e)
                if self.processo and "fermato" not in msg:
                    for _ in range(10):                  # rtl_tcp sta chiudendo? aspetta un attimo
                        if not self.processo.vivo():
                            break
                        time.sleep(0.1)
                    if not self.processo.vivo():
                        time.sleep(0.2)                  # gli ultimi messaggi
                        msg = f"rtl_tcp si è fermato: {self.processo.ultime()}"
                self.q.put(("sdr_err", (self, msg, self.dati_ok)))
        finally:
            try:
                if self.sock:
                    self.sock.close()
            except OSError:
                pass
            self.q.put(("sdr_chiuso", self))


# ------------------------------------------------------- FUNcube Dongle ---
# Il FUNcube per Windows è una scheda audio USB: sinistro = I, destro = Q.
# La frequenza e i guadagni si impostano con brevi messaggi HID (64 byte).
FCD_VID = 0x04D8
FCD_MODELLI = {0xFB31: ("FUNcube Pro+", 192000), 0xFB56: ("FUNcube Pro", 96000)}
FCD_SET_HZ, FCD_LNA, FCD_MIXER, FCD_IF_GAIN, FCD_BIAS_T = 101, 110, 114, 117, 126
FCD_API_AUDIO = ("MME", "Windows WASAPI", "Windows DirectSound")   # WDM-KS escluso: può bloccarsi


class FcdClient(threading.Thread):
    """Stessa interfaccia di RtlTcpClient (comando, campioni, stop), ma legge il FUNcube."""

    def __init__(self, out_q, precedente=None, attesa=0.0):
        super().__init__(daemon=True)
        self.q = out_q
        self.processo = None
        self.precedente = precedente    # FUNcube di prima: va chiuso del tutto prima di riaprire
        self.attesa = attesa            # dopo un errore: riprova ad aprire per qualche secondo
        self.dati_ok = False
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.hid_lock = threading.Lock()
        self.buf = np.zeros(2 * PA_N * PA_MEDIE, np.float32)
        self.tot = 0
        self.ultimo = 0.0           # ora dell'ultimo blocco audio ricevuto
        self.dev = None             # HID
        self.stream = None          # audio
        self.nome, self.sr = "FUNcube", 192000
        self.ppm = 0
        self.plus = True
        self.cmd_q = queue.Queue()  # i comandi HID li esegue il thread, non la finestra
        self.fase = "avvio"         # cosa sta facendo (si vede se resta bloccato)
        self.pronto = False

    # --- sintonia (HID)
    def _hid(self, cmd, dati=b""):
        """Invia un comando HID; True se il FUNcube risponde 'ok'."""
        if not self.dev:
            return False
        pacchetto = bytes([0, cmd]) + bytes(dati)
        pacchetto += bytes(65 - len(pacchetto))        # report ID 0 + 64 byte
        with self.hid_lock:
            try:
                self.dev.write(pacchetto)
                r = self.dev.read(64, 500)              # attesa massima 500 ms
            except (OSError, ValueError, IOError):
                return False
        return bool(r) and len(r) >= 2 and r[0] == cmd and r[1] == 1

    def comando(self, codice, valore):
        self.cmd_q.put((codice, valore))

    def _esegui(self, codice, valore):
        if codice == RTL_FREQ:
            hz = int(round(valore * (1 + self.ppm / 1e6)))
            if not self._hid(FCD_SET_HZ, struct.pack("<I", hz & 0xFFFFFFFF)):
                self.q.put(("status", "FUNcube: la sintonia non ha risposto"))
        elif codice == RTL_PPM:
            self.ppm = int(valore)
        elif codice == RTL_GAIN_MODO and self.plus:
            if valore == 0:                     # "Auto": valori tipici per l'HF
                self._hid(FCD_LNA, b"\x01")
                self._hid(FCD_MIXER, b"\x01")
                self._hid(FCD_IF_GAIN, bytes([10]))
        elif codice == RTL_GAIN and self.plus:    # valore in decimi di dB (come rtl_tcp)
            db = max(0, min(59, int(valore) // 10))
            self._hid(FCD_LNA, b"\x01" if db >= 20 else b"\x00")
            self._hid(FCD_MIXER, b"\x01")
            self._hid(FCD_IF_GAIN, bytes([db]))
        # campionamento, AGC, direct sampling: non servono col FUNcube

    # --- campioni (audio)
    def _audio(self, dati, _frame, _tempo, _stato):
        a = dati.reshape(-1)                    # I, Q, I, Q...
        nb = len(self.buf)
        with self.lock:
            if len(a) >= nb:
                self.buf[:] = a[-nb:]
            else:
                self.buf[:-len(a)] = self.buf[len(a):]
                self.buf[-len(a):] = a
            self.tot += len(a)
        self.ultimo = time.time()
        self.dati_ok = True

    def campioni(self):
        with self.lock:
            if self.tot < len(self.buf):
                return None
            return self.buf.copy()

    def stop(self):
        self.stop_evt.set()

    # --- apertura
    def _apri_hid(self):
        if os.name == "nt" and hid is None:    # Windows: nessuna libreria da installare
            self.fase = "ricerca del FUNcube tra i dispositivi USB"
            trovati = win_hid_trova(FCD_VID, list(FCD_MODELLI))
            if not trovati:
                raise OSError("FUNcube non trovato: è collegato alla USB?")
            path, pid = trovati[0]
            self.nome, self.sr = FCD_MODELLI[pid]
            self.plus = pid == 0xFB31
            self.fase = "apertura della sintonia (HID)"
            self.dev = WinHid(path)
            return
        if hid is None:
            raise OSError("manca la libreria per la sintonia del FUNcube"
                          + (f" ({HID_ERR})" if HID_ERR else "")
                          + f". Nel Prompt dei comandi scrivi:  {comando_pip('hidapi')}")
        trovati = [d for d in hid.enumerate(FCD_VID, 0) if d.get("product_id") in FCD_MODELLI]
        if not trovati:
            raise OSError("FUNcube non trovato: è collegato alla USB?")
        info = trovati[0]
        self.nome, self.sr = FCD_MODELLI[info["product_id"]]
        self.plus = info["product_id"] == 0xFB31
        if hasattr(hid, "device"):              # pacchetto "hidapi"
            d = hid.device()
            if info.get("path"):
                d.open_path(info["path"])
            else:
                d.open(FCD_VID, info["product_id"])
        else:                                   # pacchetto "hid"
            d = hid.Device(path=info["path"])
        self.dev = d

    def _apri_audio(self):
        self.fase = "ricerca della scheda audio del FUNcube"
        if sd is None:
            raise OSError("manca la libreria audio. Nel Prompt dei comandi scrivi:  "
                          + comando_pip("sounddevice"))
        apis = [a["name"] for a in sd.query_hostapis()]
        candidati = [(i, d) for i, d in enumerate(sd.query_devices())
                     if "funcube" in d["name"].lower() and d["max_input_channels"] >= 2
                     and "WDM-KS" not in (apis[d["hostapi"]] if d["hostapi"] < len(apis) else "")]
        if not candidati:
            raise OSError("Windows non vede la scheda audio del FUNcube (2 canali)")

        def ordine(c):
            api = apis[c[1]["hostapi"]] if c[1]["hostapi"] < len(apis) else ""
            return FCD_API_AUDIO.index(api) if api in FCD_API_AUDIO else len(FCD_API_AUDIO)
        ultimo_err = None
        for idx, _d in sorted(candidati, key=ordine):
            api = apis[_d["hostapi"]] if _d["hostapi"] < len(apis) else "?"
            self.fase = f"apertura della scheda audio ({api}, {self.sr} Hz)"
            try:
                s = sd.InputStream(device=idx, channels=2, samplerate=self.sr, dtype="float32",
                                   blocksize=4096, callback=self._audio)
                s.start()
                self.stream = s
                return
            except Exception as e:              # PortAudio: formato non accettato da quella API
                ultimo_err = e
        raise OSError(f"la scheda audio del FUNcube non si apre a {self.sr} Hz: {ultimo_err}")

    def run(self):
        try:
            if self.precedente is not None:
                self.fase = "chiusura del collegamento precedente"
                self.precedente.join(5)
                self.precedente = None
            fine = time.time() + self.attesa
            while True:                         # dopo un disturbo la USB può sparire per un po'
                try:
                    self._apri_hid()
                    self._apri_audio()
                    break
                except OSError:
                    self._chiudi_tutto()
                    if self.stop_evt.is_set() or time.time() >= fine:
                        raise
                    self.fase = "attesa che il FUNcube ricompaia sulla USB"
                    time.sleep(1.0)
            if self.plus:                       # niente tensione sulla presa d'antenna
                self._hid(FCD_BIAS_T, b"\x00")
            self.fase = "ricezione"
            self.pronto = True
            self.q.put(("sdr_ok", (self, f"{self.nome}, {self.sr // 1000} kHz")))
            self.ultimo = time.time()
            while not self.stop_evt.is_set():
                try:
                    self._esegui(*self.cmd_q.get(timeout=0.3))
                except queue.Empty:
                    pass
                if not self.stream.active:
                    raise OSError("la scheda audio del FUNcube si è fermata")
                if time.time() - self.ultimo > 3:
                    raise OSError("nessun dato dal FUNcube da 3 secondi (scollegato?)")
        except Exception as e:                  # anche errori imprevisti: vanno mostrati
            if not self.stop_evt.is_set():
                testo = str(e) if isinstance(e, OSError) else \
                    f"errore imprevisto durante '{self.fase}': {type(e).__name__}: {e}"
                self.q.put(("sdr_err", (self, testo, self.dati_ok)))
        finally:
            self._chiudi_tutto()
            self.q.put(("sdr_chiuso", self))

    def _chiudi_tutto(self):
        for chiudi in (lambda: self.stream.stop(), lambda: self.stream.close(),
                       lambda: self.dev.close()):
            try:
                chiudi()
            except Exception:
                pass
        self.stream = self.dev = None


# HID su Windows direttamente con le funzioni di sistema (setupapi, hid.dll, kernel32):
# così il FUNcube non ha bisogno della libreria hidapi, che non sempre si installa.
def win_hid_trova(vid, pids):
    """[(percorso, pid)] dei dispositivi HID collegati con quel VID e uno di quei PID."""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD),
                    ("d4", ctypes.c_ubyte * 8)]

    class SP_DID(ctypes.Structure):      # SP_DEVICE_INTERFACE_DATA
        _fields_ = [("cbSize", wintypes.DWORD), ("guid", GUID), ("flags", wintypes.DWORD),
                    ("riservato", ctypes.c_void_p)]

    hidd = ctypes.WinDLL("hid")
    sa = ctypes.WinDLL("setupapi", use_last_error=True)
    sa.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    sa.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND,
                                        wintypes.DWORD]
    sa.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                               ctypes.POINTER(GUID), wintypes.DWORD,
                                               ctypes.POINTER(SP_DID)]
    sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(SP_DID),
                                                    ctypes.c_void_p, wintypes.DWORD,
                                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    sa.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    g = GUID()
    hidd.HidD_GetHidGuid(ctypes.byref(g))
    info = sa.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x12)   # PRESENT | INTERFACE
    if not info or info == ctypes.c_void_p(-1).value:
        return []
    trovati = []
    try:
        i = 0
        while True:
            d = SP_DID()
            d.cbSize = ctypes.sizeof(SP_DID)
            if not sa.SetupDiEnumDeviceInterfaces(info, None, ctypes.byref(g), i, ctypes.byref(d)):
                break
            i += 1
            serve = wintypes.DWORD()
            sa.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(d), None, 0,
                                                ctypes.byref(serve), None)
            if serve.value < 6:
                continue
            buf = ctypes.create_string_buffer(serve.value + 2)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = \
                8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6        # cbSize della struttura
            if not sa.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(d), buf, serve.value,
                                                       None, None):
                continue
            percorso = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            basso = percorso.lower()
            for pid in pids:
                if f"vid_{vid:04x}&pid_{pid:04x}" in basso:
                    trovati.append((percorso, pid))
    finally:
        sa.SetupDiDestroyDeviceInfoList(info)
    return trovati


class WinHid:
    """Apre un dispositivo HID e scambia report da 65 byte (ID 0 + 64), con attesa massima."""
    LUNGHEZZA = 65

    def __init__(self, percorso):
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]
        self.OVERLAPPED = OVERLAPPED
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateEventW.restype = wintypes.HANDLE
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        for f in (k.WriteFile, k.ReadFile):
            f.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(OVERLAPPED)]
        k.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED),
                                          ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.CancelIo.argtypes = [wintypes.HANDLE]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k = k
        # lettura+scrittura, condiviso, OPEN_EXISTING, FILE_FLAG_OVERLAPPED
        h = k.CreateFileW(percorso, 0xC0000000, 3, None, 3, 0x40000000, None)
        if not h or h == ctypes.c_void_p(-1).value:
            raise OSError(f"Windows non apre il FUNcube (errore {ctypes.get_last_error()}): "
                          "è usato da un altro programma?")
        self.h = h

    def _io(self, funz, buf, attesa_ms):
        ct, k = self.ct, self.k
        ov = self.OVERLAPPED()
        ov.hEvent = k.CreateEventW(None, True, False, None)
        n = self.wt.DWORD()
        try:
            if not funz(self.h, buf, len(buf), ct.byref(n), ct.byref(ov)):
                err = ct.get_last_error()
                if err != 997:                                  # ERROR_IO_PENDING
                    raise OSError(f"errore USB {err}")
            if k.WaitForSingleObject(ov.hEvent, attesa_ms) != 0:
                k.CancelIo(self.h)
                k.GetOverlappedResult(self.h, ct.byref(ov), ct.byref(n), True)
                raise TimeoutError("il FUNcube non risponde")
            if not k.GetOverlappedResult(self.h, ct.byref(ov), ct.byref(n), False):
                raise OSError(f"errore USB {ct.get_last_error()}")
            return n.value
        finally:
            k.CloseHandle(ov.hEvent)

    def write(self, dati):
        dati = bytes(dati)[: self.LUNGHEZZA].ljust(self.LUNGHEZZA, b"\0")
        buf = self.ct.create_string_buffer(dati, self.LUNGHEZZA)
        return self._io(self.k.WriteFile, buf, 1000)

    def read(self, _n, attesa_ms=500):
        buf = self.ct.create_string_buffer(self.LUNGHEZZA)
        try:
            letti = self._io(self.k.ReadFile, buf, attesa_ms)
        except TimeoutError:
            return []
        return list(buf.raw[1:letti])          # senza il byte di report ID, come hidapi

    def close(self):
        if self.h:
            self.k.CloseHandle(self.h)
            self.h = None


def usa_funcube(modello):
    return modello.startswith("FUNcube")


# ------------------------------------------------------------------- GUI ---

MAX_SPOT = 300


class QsoDialog(tk.Toplevel):
    def __init__(self, app, call, khz, modo):
        super().__init__(app)
        self.app = app
        self.title("Log QSO")
        self.configure(bg=app.cget("bg"))
        rst = "599" if modo in ("CW", "CW-R", "RTTY-L", "RTTY-U") else "59"
        campi = [
            ("Nominativo", "call", call), ("Freq kHz", "khz", f"{khz:.1f}" if khz else ""),
            ("Modo", "mode", modo or "USB"), ("RST inviato", "rst_s", rst),
            ("RST ricevuto", "rst_r", rst), ("Nome", "nome", ""), ("Commento", "commento", ""),
        ]
        self.vars = {}
        for i, (et, k, v) in enumerate(campi):
            ttk.Label(self, text=et).grid(row=i, column=0, sticky="e", padx=6, pady=2)
            self.vars[k] = tk.StringVar(value=v)
            ttk.Entry(self, textvariable=self.vars[k], width=28).grid(row=i, column=1, padx=6)
        ttk.Button(self, text="Salva", command=self._salva).grid(
            row=len(campi), column=1, sticky="e", padx=6, pady=8)
        self.transient(app)
        self.grab_set()

    def _salva(self):
        v = {k: x.get().strip() for k, x in self.vars.items()}
        v["call"] = v["call"].upper()
        v["mode"] = v["mode"].upper()
        try:
            v["khz"] = float(v["khz"].replace(",", "."))
        except ValueError:
            messagebox.showwarning("Log", "Frequenza non valida.", parent=self)
            return
        if not v["call"]:
            messagebox.showwarning("Log", "Inserisci il nominativo.", parent=self)
            return
        self.app.salva_qso(v)
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("FT-2000D  [v55]")
        self.radio = None
        self.cluster = None
        self.q = queue.Queue()
        self.hz = None
        self.modo = None
        self.tx = False
        self.tx_timer = None
        self.stream = None          # flusso audio del waterfall
        self.wf_job = None
        self.wf_floor = None
        self.spots = []             # tutti gli spot ricevuti, per rifiltrare
        self.sweeping = False       # scope: scansione in corso
        self.scope_fermato = False
        self.scope_range = None     # (inizio_hz, fine_hz) dell'ultima scansione
        self.scope_corr, self.scope_prec = [], []
        self.scope_sporco = False
        self.rigctl = None          # ponte per SDR e altri programmi
        self.sdrpp = None           # sincronizzazione con SDR++
        self.vcom = None            # porta COM virtuale (FT-2000D finta per altri programmi)
        self.lock = False           # LOCK: manopola bloccata
        self._tune_t = 0.0          # ultima sintonia fatta da qui
        self._freq_job = self._freq_pend = None
        self.ultimo_dato = 0.0      # ultima risposta della radio (per la spia)
        self.pa = None              # panadapter: client rtl_tcp
        self.rtl_proc = None        # rtl_tcp avviato dal programma
        self.pa_riavvii = []        # riavvii automatici recenti di rtl_tcp
        self.pa_riavvio_job = None
        self.pa_pausa = False       # panadapter fermato perché si sta trasmettendo
        self.tx_radio = False       # la radio sta trasmettendo (letto via CAT)
        self.v_man_risp = tk.StringVar(value="--")   # risposta all'ultimo comando manuale
        self.pa_job = None
        self.pa_wc = None           # centro della finestra visualizzata (Hz RF)
        self.pa_sdr = None          # frequenza RF a cui è sintonizzato l'SDR
        self.pa_sr = 1_024_000
        self.pa_salta = 0.0         # scarta i dati subito dopo un cambio di frequenza
        self.pa_floor = None
        self.pa_riga = None         # ultima riga di spettro (per il mouse)
        self.pa_img = np.zeros((PA_WF, PA_W, 3), np.uint8) if NP_OK else None
        self.wf_img = np.zeros((WF_H, WF_W, 3), np.uint8) if AUDIO_OK else None
        self.log = Log(DB_PATH)
        self.cty, self.cty_err = None, ""
        self.cty_path = trova_cty(QUI)
        if self.cty_path:
            try:
                self.cty = Cty.da_file(self.cty_path)
                if not self.cty.prefissi:
                    self.cty, self.cty_err = None, "il file non sembra un cty.dat (nessun prefisso)"
            except (OSError, ValueError) as e:
                self.cty, self.cty_err = None, str(e)
        n_completati = self.log.completa_paesi(self.cty) if self.cty else 0
        self._carica_impostazioni()
        self._costruisci()
        g = self._geom_valida(self.imp["geom"].get("main"))
        if g and g.startswith("+"):
            self.geometry(g)
        for nome in self.imp["aperte"]:
            if nome in self.fin:
                self._mostra(nome)
        self.lift()
        self._orologio()
        if n_completati:
            self.v_status.set(f"Paese assegnato a {n_completati} QSO già nel log")
        self._ricarica_log()
        if not self.cty:
            self.v_status.set("cty.dat non trovato: niente paesi (vedi istruzioni nel file)")
        self.after(200, self._pump)
        self.protocol("WM_DELETE_WINDOW", self._chiudi)

    # ---- costruzione interfaccia
    def _costruisci(self):
        style = ttk.Style(self)

        def fixed_map(opt):  # bug noto di Tk: i colori dei tag non si vedono
            return [e for e in style.map("Treeview", query_opt=opt)
                    if e[:2] != ("!disabled", "!selected")]
        style.map("Treeview", foreground=fixed_map("foreground"),
                  background=fixed_map("background"))

        self.v_status = tk.StringVar(value="Pronto")
        self.v_vai = tk.StringVar(value="")
        self.v_abilita_tx = tk.BooleanVar(value=False)   # mai ricordato: è una sicurezza
        self.configure(bg=FR_FONDO)
        self.resizable(False, False)
        self._frontale()
        tk.Label(self, textvariable=self.v_status, anchor="w", bg="#0c0d0f", fg="#9aa4ad",
                 font=(self.fu, 9), padx=10, pady=3).pack(fill="x")

        # le altre funzioni stanno in finestre separate, aperte dai tasti del frontale
        self.fin, self._mostrate = {}, set()
        nb = self._crea_finestra("spettro", "Spettro")
        self.nb_spettro = nb
        self._tab_panadapter(nb)
        self._tab_mappa(nb)
        self._tab_waterfall(nb)
        self._tab_scope(nb)
        nb = self._crea_finestra("cluster", "DX Cluster")
        self._tab_cluster(nb)
        nb = self._crea_finestra("log", "Log")
        self._tab_log(nb)
        self._tab_paesi(nb)
        nb = self._crea_finestra("comandi", "Comandi")
        self._tab_comandi(nb)
        self._tab_rigctl(nb)
        self._finestra_impostazioni()
        self._info_impostazioni()
        self._applica_tema(self.v_tema.get(), salva=False)

        self.bind("<Up>", lambda _e: self._kn_ruota(12))           # frecce = manopola
        self.bind("<Down>", lambda _e: self._kn_ruota(-12))
        self.bind("<Prior>", lambda _e: self._kn_ruota(120))       # PagSu/PagGiù = 10 passi
        self.bind("<Next>", lambda _e: self._kn_ruota(-120))
        self.bind_all("<Control-l>", lambda _e: self._apri_log_dialog())

    # ---- impostazioni ricordate
    def _carica_impostazioni(self):
        porte = [p.device for p in list_ports.comports()]
        base = {"porta": porte[0] if porte else "", "baud": "4800", "stop": "2",
                "tema": self._tema_salvato(), "cl_host": "dxc.nc7j.com", "cl_porta": "7373",
                "call": "", "sdr_host": "127.0.0.1", "sdr_porta": "1234",
                "sdr_modello": "V4 (HF diretto)", "sdr_conv": "125",
                "rig_porta": str(RIGCTL_PORTA), "passo": "1000", "vcom": "",
                "spp_host": "127.0.0.1", "spp_porta": "4532", "testo": "Normale",
                "rtl_exe": "", "sdr_offset": "0", "pa_largo": True, "spot_eta": "30 min",
                "mappa_accanto": True, "vcom_pkt": True, "linee": "Solo RTS acceso", "ptt_porta": "", "ptt_modo": "RTS",
                "geom": {}, "aperte": ["cluster"]}
        try:
            with open(IMP_PATH, encoding="utf-8") as fh:
                letto = json.load(fh)
            if isinstance(letto, dict):
                base.update({k: v for k, v in letto.items()
                             if k in base and type(v) is type(base[k])})
        except (OSError, ValueError):
            pass
        if base["rig_porta"] == base["spp_porta"]:      # vecchie impostazioni: stessa porta di SDR++
            base["rig_porta"] = str(RIGCTL_PORTA if base["spp_porta"] != str(RIGCTL_PORTA) else 4534)
        self.imp = base
        S = tk.StringVar
        self.v_porta, self.v_baud, self.v_stop = S(value=base["porta"]), S(value=base["baud"]), \
            S(value=base["stop"])
        self.v_tema = S(value=base["tema"] if base["tema"] in TEMI else "Scuro")
        self.v_host, self.v_cport, self.v_call = S(value=base["cl_host"]), \
            S(value=base["cl_porta"]), S(value=base["call"])
        self.v_pa_host, self.v_pa_porta = S(value=base["sdr_host"]), S(value=base["sdr_porta"])
        self.v_pa_hf, self.v_pa_conv = S(value=base["sdr_modello"]), S(value=base["sdr_conv"])
        self.v_rig_porta = S(value=base["rig_porta"])
        self.v_ptt_porta = S(value=base["ptt_porta"])
        self.v_ptt_modo = S(value=base["ptt_modo"] if base["ptt_modo"] in PTT_MODI else "RTS")
        self.v_linee = S(value=base["linee"] if base["linee"] in LINEE_COM else "Solo RTS acceso")
        self.v_vcom = S(value=base["vcom"])
        self.v_spp_host, self.v_spp_porta = S(value=base["spp_host"]), S(value=base["spp_porta"])
        self.v_testo = S(value=base["testo"] if base["testo"] in DIM_TESTO else "Normale")
        self.v_rtl_exe = S(value=base["rtl_exe"])
        self.v_pa_off = S(value=base["sdr_offset"])
        self.v_pa_largo = tk.BooleanVar(value=base["pa_largo"])
        self.v_passo = S(value=base["passo"] if base["passo"] in PASSI else "1000")

    def _salva_impostazioni(self):
        imp = self.imp
        imp.update(porta=self.v_porta.get(), baud=self.v_baud.get(), stop=self.v_stop.get(),
                   tema=self.v_tema.get(), cl_host=self.v_host.get().strip(),
                   cl_porta=self.v_cport.get().strip(), call=self.v_call.get().strip().upper(),
                   sdr_host=self.v_pa_host.get().strip(), sdr_porta=self.v_pa_porta.get().strip(),
                   sdr_modello=self.v_pa_hf.get(), sdr_conv=self.v_pa_conv.get().strip(),
                   rig_porta=self.v_rig_porta.get().strip(), passo=self.v_passo.get(),
                   linee=self.v_linee.get(), ptt_porta=self.v_ptt_porta.get().strip(),
                   ptt_modo=self.v_ptt_modo.get(),
                   vcom=self.v_vcom.get().strip(),
                   spp_host=self.v_spp_host.get().strip(), spp_porta=self.v_spp_porta.get().strip(),
                   testo=self.v_testo.get(), rtl_exe=self.v_rtl_exe.get().strip(),
                   sdr_offset=self.v_pa_off.get().strip() or "0",
                   pa_largo=bool(self.v_pa_largo.get()),
                   spot_eta=self.v_spot_eta.get() if getattr(self, "v_spot_eta", None) else "30 min",
                   mappa_accanto=bool(getattr(self, "mappa_accanto", True)),
                   vcom_pkt=bool(self.v_vcom_pkt.get()) if getattr(self, "v_vcom_pkt", None) else True)
        geom, aperte = dict(imp.get("geom", {})), []
        try:
            geom["main"] = "+" + self.geometry().split("+", 1)[1]
            for nome, w in getattr(self, "fin", {}).items():
                if w.winfo_viewable():
                    aperte.append(nome)
                if nome in self._mostrate:          # solo le finestre aperte almeno una volta
                    geom[nome] = w.geometry()
        except (tk.TclError, IndexError):
            pass
        imp["geom"] = geom
        imp["aperte"] = [a for a in aperte if a != "impostazioni"]
        try:
            with open(IMP_PATH, "w", encoding="utf-8") as fh:
                json.dump(imp, fh, indent=1)
        except OSError:
            pass

    def _geom_valida(self, g):
        """Scarta la posizione se cade fuori dallo schermo (es. monitor scollegato)."""
        m = re.match(r"^(\d+x\d+)?\+(-?\d+)\+(-?\d+)$", g or "")
        if not m:
            return None
        x, y = int(m.group(2)), int(m.group(3))
        if -50 <= x <= self.winfo_screenwidth() - 120 and -10 <= y <= self.winfo_screenheight() - 80:
            return g
        return m.group(1)

    def _crea_finestra(self, nome, titolo, notebook=True):
        w = tk.Toplevel(self)
        w.title(f"{titolo} - FT-2000D")
        w.withdraw()
        w.protocol("WM_DELETE_WINDOW", w.withdraw)     # chiudere = nascondere
        self.fin[nome] = w                 # la geometria salvata si applica alla prima apertura
        if not notebook:
            return w
        nb = ttk.Notebook(w)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        return nb

    def _mostra(self, nome):
        w = self.fin[nome]
        if nome not in self._mostrate:
            self._mostrate.add(nome)
            self._adatta_finestra(nome)
        w.deiconify()
        w.lift()

    def _adatta_finestra(self, nome):
        """Posizione salvata, ma dimensione mai più piccola del contenuto e mai più grande
        dello schermo (le versioni vecchie potevano salvare misure ormai troppo piccole)."""
        w = self.fin[nome]
        w.update_idletasks()
        rw, rh = w.winfo_reqwidth(), w.winfo_reqheight()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        larg, alto, pos = rw, rh, ""
        g = self._geom_valida(self.imp.get("geom", {}).get(nome)) or ""
        m = re.match(r"^(?:(\d+)x(\d+))?(\+-?\d+\+-?\d+)?$", g)
        if m:
            pos = m.group(3) or ""
            if m.group(1) and nome != "impostazioni":
                larg, alto = max(int(m.group(1)), rw), max(int(m.group(2)), rh)
        larg, alto = min(larg, sw - 20), min(alto, sh - 70)
        w.geometry(f"{larg}x{alto}{pos}")

    def _alterna(self, nome):
        w = self.fin[nome]
        if w.winfo_viewable():
            w.withdraw()
        else:
            self._mostra(nome)
        self._aggiorna_spie()

    def _finestra_impostazioni(self):
        w = self._crea_finestra("impostazioni", "Impostazioni", notebook=False)
        corpo = ttk.Frame(w, padding=10)
        corpo.pack(fill="both", expand=True)
        prossima = {0: 0, 1: 0}                 # prossima riga libera di ogni colonna

        def sezione(colonna, titolo):
            fr = ttk.LabelFrame(corpo, text=titolo, padding=6)
            fr.grid(row=prossima[colonna], column=colonna, sticky="new", padx=4, pady=3)
            prossima[colonna] += 1
            return fr

        def campo(fr, r, et, var, larg=16, valori=None, fisso=False):
            ttk.Label(fr, text=et, anchor="e").grid(row=r, column=0, sticky="e", padx=(0, 6), pady=2)
            if valori is None:
                wd = ttk.Entry(fr, textvariable=var, width=larg)
            else:
                wd = ttk.Combobox(fr, textvariable=var, values=valori, width=larg,
                                  state="readonly" if fisso else "normal")
            wd.grid(row=r, column=1, sticky="w", pady=2)
            return wd

        fr = sezione(0, "Radio (CAT)")
        self.cb_porte = campo(fr, 0, "Porta COM", self.v_porta, 12,
                              [p.device for p in list_ports.comports()])
        ttk.Button(fr, text="Aggiorna", command=self._aggiorna_porte).grid(row=0, column=2, padx=6)
        campo(fr, 1, "Baud", self.v_baud, 8, ["4800", "9600", "19200", "38400"])
        campo(fr, 2, "Stop bit", self.v_stop, 4, ["1", "2"])
        campo(fr, 3, "Linee DTR/RTS", self.v_linee, 18, LINEE_COM, True)
        campo(fr, 5, "Porta PTT interfaccia", self.v_ptt_porta, 12,
              [""] + [p.device for p in list_ports.comports()])
        campo(fr, 6, "PTT comandato da", self.v_ptt_modo, 14, PTT_MODI, True)
        ttk.Label(fr, text="Es. MAD: COM10. La porta resta a riposo e si attiva solo in TX. "
                           "Vuoto = non usata.", font=("TkDefaultFont", 8)).grid(
            row=7, column=0, columnspan=3, sticky="w")
        ttk.Label(fr, text="Se la radio va in TX appena ti colleghi, prova \"DTR e RTS spenti\".",
                  font=("TkDefaultFont", 8)).grid(row=4, column=0, columnspan=3, sticky="w")
        fr = sezione(0, "DX Cluster")
        campo(fr, 0, "Server", self.v_host, 22)
        campo(fr, 1, "Porta", self.v_cport, 8)
        campo(fr, 2, "Il tuo nominativo", self.v_call, 12)
        fr = sezione(0, "Aspetto delle finestre")
        cb = campo(fr, 0, "Tema", self.v_tema, 14, list(TEMI), True)
        cb.bind("<<ComboboxSelected>>", lambda _e: self._applica_tema(self.v_tema.get(), salva=False))
        cb = campo(fr, 1, "Dimensione testo", self.v_testo, 14, list(DIM_TESTO), True)
        cb.bind("<<ComboboxSelected>>", lambda _e: self._applica_tema(self.v_tema.get(), salva=False))

        fr = sezione(1, "SDR per il panadapter (rtl_tcp o FUNcube)")
        campo(fr, 0, "Indirizzo", self.v_pa_host, 16)
        campo(fr, 1, "Porta", self.v_pa_porta, 8)
        campo(fr, 2, "Modello", self.v_pa_hf, 20,
              ["V4 (HF diretto)", "V3 direct sampling Q", "Upconverter esterno",
               "FUNcube Pro+"], True)
        campo(fr, 3, "Upconverter MHz", self.v_pa_conv, 8)
        campo(fr, 4, "rtl_tcp.exe", self.v_rtl_exe, 20)
        ttk.Button(fr, text="Sfoglia...", command=self._scegli_rtl_exe).grid(row=4, column=2, padx=4)
        ttk.Label(fr, text="Se indicato, il programma avvia rtl_tcp da solo quando premi SDR.\n"
                           "FUNcube Pro+: indirizzo, porta e rtl_tcp non servono.").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(2, 0))
        fr = sezione(1, "SDR++ (modulo Rigctl Server)")
        campo(fr, 0, "Indirizzo", self.v_spp_host, 16)
        campo(fr, 1, "Porta", self.v_spp_porta, 8)
        fr = sezione(1, "Ponte rigctl (WSJT-X, log...)")
        campo(fr, 0, "Porta", self.v_rig_porta, 8)
        campo(fr, 1, "COM virtuale", self.v_vcom, 8)

        fondo = ttk.Frame(corpo)
        fondo.grid(row=max(prossima.values()), column=0, columnspan=2, sticky="ew", padx=4,
                   pady=(8, 0))
        ttk.Label(fondo, text="Porte e indirizzi valgono dal prossimo collegamento.").pack(side="left")
        ttk.Button(fondo, text="Salva", command=self._imp_salva).pack(side="right")
        corpo.columnconfigure(0, weight=1)
        corpo.columnconfigure(1, weight=1)

    def _scegli_rtl_exe(self):
        path = filedialog.askopenfilename(
            parent=self.fin["impostazioni"], title="Dov'è rtl_tcp.exe? (cartella x64 di RTL-SDR Blog)",
            filetypes=[("rtl_tcp", "rtl_tcp*.exe"), ("Programmi", "*.exe"), ("Tutti i file", "*.*")])
        if path:
            self.v_rtl_exe.set(os.path.normpath(path))

    def _aggiorna_porte(self):
        porte = [p.device for p in list_ports.comports()]
        self.cb_porte.configure(values=porte)
        if porte and self.v_porta.get() not in porte:
            self.v_porta.set(porte[0])

    def _imp_salva(self):
        self.v_call.set(self.v_call.get().strip().upper())
        self._applica_tema(self.v_tema.get(), salva=False)
        if self.pa:
            self._pa_configura()
        self._info_impostazioni()
        self._salva_impostazioni()
        self.fin["impostazioni"].withdraw()
        self.v_status.set("Impostazioni salvate")

    def _info_impostazioni(self):
        call = self.v_call.get().strip().upper()
        self.lbl_cl.config(text=f"{self.v_host.get()}:{self.v_cport.get()}    "
                                f"nominativo: {call or '(da inserire in Impostazioni)'}")
        modello = self.v_pa_hf.get()
        if usa_funcube(modello):
            self.lbl_pa_cfg.config(text=f"{modello}  -  scheda audio USB")
            return
        if modello.startswith("Upconverter"):
            modello += f" {self.v_pa_conv.get()} MHz"
        auto = "  -  avvio automatico" if self.v_rtl_exe.get().strip() else ""
        self.lbl_pa_cfg.config(text=f"rtl_tcp {self.v_pa_host.get()}:{self.v_pa_porta.get()}  "
                                    f"-  {modello}{auto}")

    # ---- frontale stile radio
    FR_W, FR_H, DISP_W = 1016, 452, 988

    def _font_ui(self):
        from tkinter import font as tkfont
        presenti = set(tkfont.families(self))
        for nome in ("Segoe UI", "Helvetica Neue", "Arial", "DejaVu Sans", "Liberation Sans"):
            if nome in presenti:
                return nome
        return "TkDefaultFont"

    def _incisa(self, x1, x2, y, testo):
        """Scritta 'incisa' sul pannello con una linea fino alla fine del gruppo."""
        cv = self.cv_fr
        t = cv.create_text(x1, y, anchor="w", text=testo, fill="#8b939b", font=(self.fu, 7, "bold"))
        bb = cv.bbox(t)
        if bb and bb[2] + 6 < x2:
            cv.create_line(bb[2] + 6, y, x2, y, fill="#3d4248")

    def _frontale(self):
        self.fu = self._font_ui()
        cv = tk.Canvas(self, width=self.FR_W, height=self.FR_H, bg=FR_FONDO, highlightthickness=0)
        cv.pack()
        self.cv_fr = cv
        self.tasti, self._cache_fr = {}, {}
        for y in range(0, self.FR_H, 2):                      # pannello: gradiente leggero
            cv.create_line(0, y, self.FR_W, y, width=2,
                           fill=mescola("#2c2f33", "#141517", y / self.FR_H))
        cv.create_text(18, 13, anchor="w", text="FT-2000D", fill="#d0d5da",
                       font=(self.fu, 10, "bold"))
        cv.create_text(94, 13, anchor="w", text="HF TRANSCEIVER  ·  CAT CONTROL",
                       fill="#7d858d", font=(self.fu, 7, "bold"))

        cv.create_polygon(*rett_pts(8, 24, self.FR_W - 8, 176, 8), smooth=True,     # display
                          fill="#020303", outline="#474c52", width=2)
        disp = self._pannello(cv)
        cv.create_window(14, 30, anchor="nw", window=disp, width=self.DISP_W, height=self.PAN_H)

        R = (196, 244, 306, 354)                                # righe dei tasti
        kw, kh, g = 72, 40, 8
        x0 = 18                                                 # funzioni e modi a sinistra
        self._incisa(x0, x0 + 4 * kw + 3 * g, 187, "FUNZIONI")
        self._incisa(x0, x0 + 4 * kw + 3 * g, 297, "MODO")
        funzioni = [
            [("att", "ATT", lambda: self._cicla("RA0", ["0", "1", "2", "3"])),
             ("ipo", "IPO/AMP", lambda: self._cicla("PA0", ["0", "1", "2"])),
             ("nb", "NB", lambda: self._cicla("NB0", ["0", "1"])),
             ("dnr", "DNR", lambda: self._cicla("NR0", ["0", "1"]))],
            [("agc", "AGC", lambda: self._cicla("GT0", ["4", "1", "2", "3"])),
             ("nar", "NAR", lambda: self._cicla("NA0", ["0", "1"])),
             ("txen", "TX EN", self._tx_en),
             ("mox", "MOX", self._mox)],
        ]
        for riga, y in zip(funzioni, R[:2]):
            for i, (nome, et, cmd) in enumerate(riga):
                self._tasto(nome, x0 + i * (kw + g), y, kw, kh, et, cmd)
        modi = [["LSB", "USB", "CW", "AM"], ["FM", "PKT-U", "RTTY-L", "CW-R"]]
        for riga, y in zip(modi, R[2:]):
            for i, m in enumerate(riga):
                self._tasto("m_" + m, x0 + i * (kw + g), y, kw, kh, m.replace("-L", ""),
                            lambda c=MODI[m]: self._cmd(f"MD0{c};"))

        bw, xb = 96, self.FR_W - 18 - 308                      # bande e VFO a destra
        self._incisa(xb, self.FR_W - 18, 187, "BANDA")
        self._incisa(xb, self.FR_W - 18, 297, "")
        bande = list(BS_CODICI.items())
        celle = [(n, f"{n[:-1]}", lambda c=c: self._cmd(f"BS{c};")) for n, c in bande]
        celle += [("ab", "A = B", lambda: self._cmd("AB;")),
                  ("sv", "A / B", lambda: self._cmd("SV;"))]
        for i, (nome, et, cmd) in enumerate(celle):
            r, c = divmod(i, 3)
            self._tasto("b_" + nome, xb + c * (bw + 10), R[r], bw, kh, et, cmd,
                        led=not nome.startswith(("ab", "sv")))

        cx = (x0 + 4 * kw + 3 * g + xb) / 2                     # manopola al centro
        self._manopola(cx, 289, 80)
        xs, xd = cx - 166, cx + 96                              # colonne accanto alla manopola
        self._tasto("passo", xs, R[0], 70, kh, "PASSO", self._cambia_passo, led=False)
        self._tasto("lock", xs, R[1], 70, kh, "LOCK", self._lock)
        self._tasto("logqso", xs, R[3], 70, kh, "LOG\nQSO", self._apri_log_dialog, led=False)
        self._incisa(xd, xd + 70, 187, "kHz")
        e = tk.Entry(cv, textvariable=self.v_vai, justify="right", relief="flat",
                     bg="#05080a", fg=VFO_COLORE, insertbackground=VFO_COLORE,
                     font=(self._font_lcd(), 13, "bold"), highlightthickness=1,
                     highlightbackground="#474c52", highlightcolor=VFO_COLORE)
        e.bind("<Return>", lambda _e: self._vai_freq())
        cv.create_window(xd, R[0] + 5, anchor="nw", window=e, width=70, height=30)
        self._tasto("ent", xd, R[1], 70, kh, "ENT", self._vai_freq, led=False)

        cv.create_line(14, 398, self.FR_W - 14, 398, fill="#0b0c0d")     # fascia in basso
        cv.create_line(14, 399, self.FR_W - 14, 399, fill="#3a3e43")
        self._incisa(18, 540, 410, "FINESTRE")
        for i, (nome, et) in enumerate([("spettro", "SPETTRO"), ("cluster", "CLUSTER"),
                                        ("log", "LOG"), ("comandi", "COMANDI"),
                                        ("impostazioni", "IMPOSTAZIONI")]):
            self._tasto("w_" + nome, 18 + i * 104, 418, 96 if i < 4 else 110, 28, et,
                        lambda n=nome: self._alterna(n))
        self._incisa(600, self.FR_W - 18, 410, "COLLEGAMENTI  (clic = collega / scollega)")
        for i, (nome, et, cmd) in enumerate([("radio", "RADIO", self._toggle_radio),
                                             ("cluster", "CLUSTER", self._toggle_cluster),
                                             ("sdr", "SDR", self._pa_toggle),
                                             ("sdrpp", "SDR++", self._toggle_sdrpp),
                                             ("ponte", "PONTE", self._rigctl_toggle)]):
            self._tasto("c_" + nome, 600 + i * 80, 418, 74, 28, et, cmd)
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            cv.bind(ev, self._rotella)

    def _tasto(self, nome, x, y, w, h, testo, comando, led=True):
        """Tasto disegnato sul pannello, con LED opzionale sopra la scritta."""
        cv, tag = self.cv_fr, "k_" + nome
        cv.create_polygon(*rett_pts(x + 1, y + 2, x + w + 1, y + h + 2, 6), smooth=True,
                          fill="#060708", tags=tag)
        corpo = cv.create_polygon(*rett_pts(x, y, x + w, y + h, 6), smooth=True,
                                  fill=K_FACCIA, outline="#0b0c0d", tags=tag)
        cv.create_line(x + 7, y + 1, x + w - 7, y + 1, fill="#626870", tags=tag)
        l = None
        if led:
            l = cv.create_rectangle(x + w / 2 - 11, y + 5, x + w / 2 + 11, y + 8,
                                    width=0, fill=LED_OFF, tags=tag)
        dim = 8 if "\n" in testo or len(testo) > 9 else 9
        t = cv.create_text(x + w / 2, y + h / 2 + (3 if led else 0), text=testo, fill=K_TESTO,
                           justify="center", font=(self.fu, dim, "bold"), tags=tag)

        def premi(_e):
            cv.itemconfig(corpo, fill=K_PREMUTO)
            self.after(110, lambda: cv.itemconfig(corpo, fill=K_FACCIA))
            comando()
        cv.tag_bind(tag, "<Button-1>", premi)
        cv.tag_bind(tag, "<Enter>", lambda _e: cv.configure(cursor="hand2"))
        cv.tag_bind(tag, "<Leave>", lambda _e: cv.configure(cursor=""))
        self.tasti[nome] = {"corpo": corpo, "testo": t, "led": l}

    def _kset(self, nome, testo=None, led=None, attivo=True):
        """Cambia scritta, LED e stato di un tasto (solo se cambiano davvero)."""
        k, c, cv = self.tasti[nome], self._cache_fr.setdefault(nome, {}), self.cv_fr
        if testo is not None and c.get("testo") != testo:
            cv.itemconfig(k["testo"], text=testo)
            c["testo"] = testo
        col = K_TESTO if attivo else K_SPENTO
        if c.get("col") != col:
            cv.itemconfig(k["testo"], fill=col)
            c["col"] = col
        if k["led"] is not None:
            lc = led or LED_OFF
            if c.get("led") != lc:
                cv.itemconfig(k["led"], fill=lc)
                c["led"] = lc

    def _cicla(self, pref, valori):
        """Tasti come sulla radio: ogni pressione passa al valore successivo."""
        att = self.st.get(pref, "")[:1]
        if pref == "GT0" and att in ("5", "6"):
            att = "4"
        i = valori.index(att) if att in valori else -1
        self._cmd(f"{pref}{valori[(i + 1) % len(valori)]};")

    def _tx_en(self):
        self.v_abilita_tx.set(not self.v_abilita_tx.get())
        self._abilita_tx()
        self.v_status.set("TX abilitato: MOX trasmette (antenna o carico collegati!)"
                          if self.v_abilita_tx.get() else "TX disabilitato")

    def _mox(self):
        if not self.radio:
            self.v_status.set("Connetti prima la radio.")
        elif not self.v_abilita_tx.get():
            self.v_status.set("Per trasmettere premi prima TX EN.")
        else:
            self._toggle_tx()

    def _cambia_passo(self):
        i = PASSI.index(self.v_passo.get()) if self.v_passo.get() in PASSI else 3
        self.v_passo.set(PASSI[(i + 1) % len(PASSI)])
        self._aggiorna_frontale()

    def _lock(self):
        self.lock = not self.lock
        self.v_status.set("Manopola bloccata" if self.lock else "Manopola sbloccata")
        self._aggiorna_frontale()

    def _aggiorna_frontale(self):
        if not getattr(self, "tasti", None):
            return
        st, r = self.st, self.radio is not None
        att = {"0": "OFF", "1": "-6 dB", "2": "-12 dB", "3": "-18 dB"}.get(st.get("RA0", "")[:1])
        self._kset("att", f"ATT\n{att or '--'}", LED_ARANCIO if att and att != "OFF" else None, r)
        ipo = {"0": "IPO", "1": "AMP 1", "2": "AMP 2"}.get(st.get("PA0", "")[:1])
        self._kset("ipo", f"IPO/AMP\n{ipo or '--'}",
                   LED_ARANCIO if ipo == "IPO" else (LED_VERDE if ipo else None), r)
        agc = {"0": "OFF", "1": "FAST", "2": "MID", "3": "SLOW"}.get(st.get("GT0", "")[:1],
                                                                       "AUTO" if st.get("GT0") else "--")
        self._kset("agc", f"AGC\n{agc}", None, r)
        for nome, pref in (("nb", "NB0"), ("dnr", "NR0"), ("nar", "NA0")):
            self._kset(nome, None, LED_VERDE if st.get(pref, "")[:1] in ("1", "2") else None, r)
        self._kset("txen", None, LED_ARANCIO if self.v_abilita_tx.get() else None, r)
        self._kset("mox", None, LED_ROSSO if self.tx else None, r and self.v_abilita_tx.get())
        for m in ("LSB", "USB", "CW", "AM", "FM", "PKT-U", "RTTY-L", "CW-R"):
            self._kset("m_" + m, None, LED_VERDE if self.modo == m else None, r)
        banda = banda_di(self.hz / 1000) if self.hz else "?"
        for nome in BS_CODICI:
            self._kset("b_" + nome, None, LED_VERDE if nome == banda else None, r)
        self._kset("b_ab", None, None, r)
        self._kset("b_sv", None, None, r)
        p = int(self.v_passo.get())
        self._kset("passo", f"PASSO\n{p // 1000} kHz" if p >= 1000 else f"PASSO\n{p} Hz")
        self._kset("lock", None, LED_ARANCIO if self.lock else None)
        self._kset("ent", None, None, r)

    def _aggiorna_spie(self):
        if not getattr(self, "tasti", None):
            return
        for nome, w in self.fin.items():
            self._kset("w_" + nome, led=LED_VERDE if w.winfo_viewable() else None)
        dati = self.radio and time.time() - self.ultimo_dato < 3
        self._kset("c_radio", led=LED_VERDE if dati else (LED_ARANCIO if self.radio else None))
        cl = self.cluster
        self._kset("c_cluster", led=LED_VERDE if cl and cl.connesso
                   else (LED_ARANCIO if cl else None))
        self._kset("c_sdr", led=LED_VERDE if self.pa and self.pa_job
                   else (LED_ARANCIO if self.pa or self.pa_pausa else None))
        rg = self.rigctl
        self._kset("c_ponte", led=LED_VERDE if rg and rg.attivo else (LED_ARANCIO if rg else None))
        sp = self.sdrpp
        self._kset("c_sdrpp", led=LED_VERDE if sp and sp.connesso else (LED_ARANCIO if sp else None))

    def _orologio(self):
        ora = datetime.datetime.now(datetime.timezone.utc)
        self.cv_pan.itemconfig(self.p_utc, text=ora.strftime("%H:%M"))
        self.cv_pan.itemconfig(self.p_data, text=ora.strftime("%d/%m/%Y"))
        self.after(1000 - ora.microsecond // 1000 + 5, self._orologio)

    # ---- manopola VFO
    def _manopola(self, cx, cy, r):
        cv = self.cv_fr
        self.kn = {"cx": cx, "cy": cy, "r": r, "ang": 90.0, "acc": 0.0, "last": None}
        cv.create_oval(cx - r - 11, cy - r - 11, cx + r + 11, cy + r + 11,
                       fill="#0a0b0c", outline="#40454b", width=2)              # ghiera
        cv.create_polygon(cx - 5, cy - r - 23, cx + 5, cy - r - 23, cx, cy - r - 15,
                          fill="#ffa31a", outline="")                           # indice
        cv.create_oval(cx - r, cy - r + 4, cx + r, cy + r + 4, fill="#020203", width=0)
        cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill="#202326", outline="#0d0e0f",
                       tags="manopola")
        self.kn_zigr = [cv.create_line(0, 0, 0, 0, width=2, tags="manopola",
                                       fill="#565b62" if i % 2 else "#121315")
                        for i in range(72)]
        for rr, col, dx, dy in ((r - 9, "#2c3034", 0, 0), (r - 16, "#33373c", -2, -3),
                                (r - 30, "#3b4045", -4, -6), (r - 48, "#43494f", -5, -8)):
            cv.create_oval(cx + dx - rr, cy + dy - rr, cx + dx + rr, cy + dy + rr,
                           fill=col, width=0, tags="manopola")
        cv.create_arc(cx - r + 10, cy - r + 10, cx + r - 10, cy + r - 10, start=95, extent=80,
                      style="arc", outline="#6c737a", width=2, tags="manopola")
        self.kn_foro = cv.create_oval(0, 0, 0, 0, fill="#17191b", outline="#5f656c",
                                      tags="manopola")
        self.kn_ombra = cv.create_arc(0, 0, 0, 0, start=30, extent=150, style="arc",
                                      outline="#08090a", width=2, tags="manopola")
        cv.create_text(cx, cy + r + 22, text="MAIN DIAL", fill="#7d858d",
                       font=(self.fu, 7, "bold"))
        cv.tag_bind("manopola", "<ButtonPress-1>", self._kn_premi)
        cv.tag_bind("manopola", "<B1-Motion>", self._kn_trascina)
        cv.tag_bind("manopola", "<ButtonRelease-1>", lambda _e: self.kn.update(last=None))
        cv.tag_bind("manopola", "<Enter>", lambda _e: cv.configure(cursor="hand2"))
        cv.tag_bind("manopola", "<Leave>", lambda _e: cv.configure(cursor=""))
        self._kn_disegna()

    def _kn_disegna(self):
        k, cv = self.kn, self.cv_fr
        cx, cy, r = k["cx"], k["cy"], k["r"]
        for i, it in enumerate(self.kn_zigr):
            a = math.radians(k["ang"] + i * 5)
            c, s = math.cos(a), -math.sin(a)
            cv.coords(it, cx + (r - 7) * c, cy + (r - 7) * s, cx + (r - 1) * c, cy + (r - 1) * s)
        a = math.radians(k["ang"])
        fx, fy = cx + r * 0.58 * math.cos(a), cy - r * 0.58 * math.sin(a)
        cv.coords(self.kn_foro, fx - 12, fy - 12, fx + 12, fy + 12)
        cv.coords(self.kn_ombra, fx - 10, fy - 10, fx + 10, fy + 10)

    def _kn_angolo(self, e):
        return math.degrees(math.atan2(-(e.y - self.kn["cy"]), e.x - self.kn["cx"]))

    def _kn_premi(self, e):
        self.kn["last"] = self._kn_angolo(e)

    def _kn_trascina(self, e):
        if self.kn["last"] is None:
            return
        a = self._kn_angolo(e)
        d = (a - self.kn["last"] + 180) % 360 - 180
        self.kn["last"] = a
        self._kn_ruota(-d)                   # senso orario = frequenza su

    def _kn_ruota(self, gradi):
        """Gira la manopola disegnata; ogni 12 gradi (30 scatti al giro) = un passo."""
        if self.lock:
            self.v_status.set("Manopola bloccata: premi LOCK per sbloccarla.")
            return
        k = self.kn
        k["ang"] -= gradi
        self._kn_disegna()
        k["acc"] += gradi
        scatti = int(k["acc"] / 12)
        if scatti:
            k["acc"] -= scatti * 12
            self._passo(scatti)

    # ---- pannello stile FT-2000D
    PAN_H = 140
    MET_CX, MET_CY, MET_R = 123, 152, 100          # strumento: perno (sotto il bordo) e raggio

    def _font_lcd(self):
        """Primo font a larghezza fissa disponibile (Consolas su Windows)."""
        from tkinter import font as tkfont
        presenti = set(tkfont.families(self))
        for nome in ("Consolas", "Cascadia Mono", "DejaVu Sans Mono", "Menlo",
                     "Liberation Mono", "Courier New"):
            if nome in presenti:
                return nome
        return "Courier"

    def _pannello(self, parent):
        f = self._font_lcd()
        cv = tk.Canvas(parent, height=self.PAN_H, width=self.DISP_W, bg=LCD_FONDO,
                       highlightthickness=0)
        self.cv_pan = cv
        self.s_val, self.st = None, {}             # S-meter e stati letti dalla radio
        self.ago_db, self.ago_job = float(S_MIN), None
        self._strumento(cv, f)

        # riga indicatori di ricezione e funzioni
        x = 262
        self.ind = {}
        for chiave, et in (("PA0", "IPO"), ("RA0", "ATT"), ("GT0", "AGC")):
            cv.create_text(x, 16, anchor="w", text=et, fill="#6f8794", font=(f, 8, "bold"))
            self.ind[chiave] = cv.create_text(x + 28, 16, anchor="w", text="--",
                                              font=(f, 10, "bold"))
            x += 80
        for chiave in ("NB", "DNR", "NAR", "TX"):
            r = cv.create_rectangle(x, 8, x + 40, 24, width=1)
            t = cv.create_text(x + 20, 16, text=chiave, font=(f, 9, "bold"))
            self.ind[chiave] = (r, t)
            x += 46

        # VFO-A: modo, banda e frequenza grande
        self.p_modo_r = cv.create_rectangle(262, 46, 322, 70, width=1)
        self.p_modo = cv.create_text(292, 58, text="---", font=(f, 12, "bold"))
        cv.create_text(292, 90, text="VFO-A", fill="#6f8794", font=(f, 9, "bold"))
        self.p_banda = cv.create_text(292, 110, text="", font=(f, 11, "bold"))
        self.cifre_a = Cifre7(cv, 336, 40, "DD.DDD.dd", (34, 62, 7), (20, 36, 5), VFO_COLORE)

        # VFO-B (area secondaria a destra)
        xb = self.cifre_a.fine_x + 22
        cv.create_line(xb - 12, 36, xb - 12, 128, fill="#26323a")
        cv.create_text(xb, 46, anchor="w", text="VFO-B", fill="#6f8794", font=(f, 9, "bold"))
        self.p_modo_b = cv.create_text(xb + 56, 46, anchor="w", text="", font=(f, 10, "bold"))
        self.cifre_b = Cifre7(cv, xb, 62, "DD.DDD.dd", (20, 36, 5), (13, 22, 3), LCD_TESTO)
        self.p_banda_b = cv.create_text(xb, 118, anchor="w", text="", font=(f, 10, "bold"))

        # orologio UTC
        cv.create_text(self.DISP_W - 18, 46, anchor="e", text="UTC", fill="#6f8794",
                       font=(f, 9, "bold"))
        self.p_utc = cv.create_text(self.DISP_W - 18, 80, anchor="e", text="--:--",
                                    fill=LCD_TESTO, font=(f, 24, "bold"))
        self.p_data = cv.create_text(self.DISP_W - 18, 112, anchor="e", text="",
                                     fill="#6f8794", font=(f, 9, "bold"))
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            cv.bind(ev, self._rotella)
        return cv

    def _ago_angolo(self, db):
        db = min(max(db, S_MIN), S_MAX)
        return math.radians(140 - (db - S_MIN) / (S_MAX - S_MIN) * 100)

    def _strumento(self, cv, f):
        """Strumento analogico illuminato con scala S1...S9+60 e lancetta."""
        x0, y0, x1, y1 = 8, 6, 238, 134
        cx, cy, r = self.MET_CX, self.MET_CY, self.MET_R
        cv.create_rectangle(x0, y0, x1, y1, fill="#efe0b4", outline="#3a3a3a", width=2)
        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=40, extent=100,
                      style="arc", outline="#202020", width=2)
        a0 = math.degrees(self._ago_angolo(0))
        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=40, extent=a0 - 40,
                      style="arc", outline="#c81e1e", width=4)
        for db in list(range(-48, 1, 6)) + list(range(10, S_MAX + 1, 10)):   # tacche
            a = self._ago_angolo(db)
            lungo = db in (-48, -36, -24, -12, 0, 20, 40, 60)
            r1 = r - (8 if lungo else 5)
            col = "#c81e1e" if db > 0 else "#202020"
            cv.create_line(cx + r1 * math.cos(a), cy - r1 * math.sin(a),
                           cx + (r + 1) * math.cos(a), cy - (r + 1) * math.sin(a),
                           fill=col, width=2 if lungo else 1)
        for et, db in (("1", -48), ("3", -36), ("5", -24), ("7", -12), ("9", 0),
                       ("+20", 20), ("+40", 40), ("+60", 60)):
            a = self._ago_angolo(db)
            cv.create_text(cx + (r + 12) * math.cos(a), cy - (r + 12) * math.sin(a), text=et,
                           fill="#c81e1e" if db > 0 else "#202020", font=(f, 9, "bold"))
        cv.create_text(30, 100, text="S", fill="#202020", font=(f, 14, "bold"))
        cv.create_text(214, 100, text="dB", fill="#c81e1e", font=(f, 9, "bold"))
        self.p_ago = cv.create_line(0, 0, 0, 0, fill="#141414", width=2)
        cv.create_rectangle(x0 + 2, 112, x1 - 2, y1 - 2, fill="#26282a", width=0)  # copre il perno
        self.p_stesto = cv.create_text((x0 + x1) / 2, 123, text="S --", fill="#efe0b4",
                                       font=(f, 10, "bold"))
        cv.coords(self.p_ago, *self._ago_xy(self.ago_db))

    def _ago_xy(self, db):
        a = self._ago_angolo(db)
        cx, cy, r = self.MET_CX, self.MET_CY, self.MET_R
        return (cx + 30 * math.cos(a), cy - 30 * math.sin(a),
                cx + (r - 3) * math.cos(a), cy - (r - 3) * math.sin(a))

    def _anima_ago(self):
        """La lancetta va verso il valore letto con un movimento morbido, come uno strumento vero."""
        self.ago_job = None
        bersaglio = s_db(self.s_val) if self.s_val is not None else float(S_MIN)
        d = bersaglio - self.ago_db
        self.ago_db = self.ago_db + d * 0.35 if abs(d) > 0.3 else bersaglio
        self.cv_pan.coords(self.p_ago, *self._ago_xy(self.ago_db))
        if self.ago_db != bersaglio:
            self.ago_job = self.after(40, self._anima_ago)

    def _pannello_colori(self, t):
        self.p_col = t
        self._aggiorna_pannello()

    def _acceso(self, it, si):
        self.cv_pan.itemconfig(it, fill=LCD_TESTO if si else LCD_SPENTO)

    def _aggiorna_pannello(self):
        if not getattr(self, "p_col", None):
            return
        cv, st = self.cv_pan, self.st
        self.cifre_a.mostra(cifre_freq(self.hz) if self.hz else None)
        banda = banda_di(self.hz / 1000) if self.hz else "?"
        cv.itemconfig(self.p_modo, text=self.modo or "---")
        self._acceso(self.p_modo, self.modo)
        cv.itemconfig(self.p_modo_r, outline=LCD_TESTO if self.modo else LCD_SPENTO)
        cv.itemconfig(self.p_banda, text=banda if banda != "?" else "")
        self._acceso(self.p_banda, True)
        fb = st.get("FB", "")
        fb_hz = int(fb) if fb.isdigit() and int(fb) > 0 else None
        self.cifre_b.mostra(cifre_freq(fb_hz) if fb_hz else None)
        cv.itemconfig(self.p_modo_b, text=MODI_INV.get(st.get("MD1", "")[:1], ""))
        self._acceso(self.p_modo_b, True)
        bb = banda_di(fb_hz / 1000) if fb_hz else "?"
        cv.itemconfig(self.p_banda_b, text=bb if bb != "?" else "")
        self._acceso(self.p_banda_b, True)
        valori = {"PA0": {"0": "IPO", "1": "AMP1", "2": "AMP2"},
                  "RA0": {"0": "OFF", "1": "-6", "2": "-12", "3": "-18"},
                  "GT0": {"0": "OFF", "1": "FAST", "2": "MID", "3": "SLOW",
                          "4": "AUTO", "5": "AUTO", "6": "AUTO"}}
        for chiave, mappa in valori.items():
            v = mappa.get(st.get(chiave, "")[:1])
            cv.itemconfig(self.ind[chiave], text=v or "--")
            self._acceso(self.ind[chiave], v)
        for chiave, si in (("NB", st.get("NB0", "")[:1] in ("1", "2")),
                           ("DNR", st.get("NR0", "")[:1] == "1"),
                           ("NAR", st.get("NA0", "")[:1] == "1")):
            r, t = self.ind[chiave]
            cv.itemconfig(r, outline=LCD_TESTO if si else LCD_SPENTO, fill="")
            self._acceso(t, si)
        r, t = self.ind["TX"]
        if self.tx or self.tx_radio:
            cv.itemconfig(r, outline="#ff5050", fill="#c0161b")
            cv.itemconfig(t, fill="#ffffff")
        else:
            cv.itemconfig(r, outline=LCD_SPENTO, fill="")
            cv.itemconfig(t, fill=LCD_SPENTO)
        if self.s_val is None:
            cv.itemconfig(self.p_stesto, text="S --")
        else:
            db = s_db(self.s_val)
            cv.itemconfig(self.p_stesto, text=f"{s_testo(db)}   {db:+.0f} dB")
        if not self.ago_job:
            self._anima_ago()
        self._aggiorna_frontale()

    def _tema_salvato(self):
        try:
            with open(TEMA_PATH, encoding="utf-8") as f:
                nome = f.read().strip()
            return nome if nome in TEMI else "Scuro"
        except OSError:
            return "Scuro"

    def _applica_tema(self, nome, salva=True):
        t = TEMI.get(nome, TEMI["Scuro"])
        bg, fg, campo, acc = t["bg"], t["fg"], t["campo"], t["accento"]
        st = ttk.Style(self)
        st.theme_use("clam")                 # il tema che accetta i colori personalizzati
        from tkinter import font as tkfont
        dim = DIM_TESTO.get(self.v_testo.get(), 9) if hasattr(self, "v_testo") else 9
        for nome_font in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            try:
                tkfont.nametofont(nome_font).configure(size=dim)
            except tk.TclError:
                pass
        for w in getattr(self, "fin", {}).values():   # il frontale ha colori fissi
            w.configure(bg=bg)
        st.configure(".", background=bg, foreground=fg, fieldbackground=campo)
        st.configure("TFrame", background=bg)
        st.configure("TLabel", background=bg, foreground=fg)
        st.configure("TLabelframe", background=bg, bordercolor=acc)
        st.configure("TLabelframe.Label", background=bg, foreground=fg)
        st.configure("TButton", background=TASTO_FONDO, foreground=TASTO_TESTO,
                     bordercolor=TASTO_BORDO, lightcolor=TASTO_BORDO, darkcolor="#000000")
        st.map("TButton", background=[("disabled", campo), ("pressed", TASTO_TESTO),
                                      ("active", TASTO_SOPRA)],
               foreground=[("disabled", "#666666"), ("pressed", "#000000")],
               bordercolor=[("active", TASTO_TESTO)])
        st.configure("TCheckbutton", background=bg, foreground=fg)
        st.map("TCheckbutton", background=[("active", bg)])
        st.configure("TEntry", fieldbackground=campo, foreground=fg, insertcolor=fg)
        st.configure("TCombobox", fieldbackground=campo, background=campo,
                     foreground=fg, arrowcolor=fg, selectbackground=campo,
                     selectforeground=fg)
        st.map("TCombobox", fieldbackground=[("readonly", campo)],
               foreground=[("readonly", fg)])
        st.configure("TNotebook", background=bg, bordercolor=acc)
        st.configure("TNotebook.Tab", background=campo, foreground=fg)
        st.map("TNotebook.Tab", background=[("selected", TASTO_FONDO)],
               foreground=[("selected", TASTO_TESTO)])
        st.configure("Treeview", background=campo, fieldbackground=campo, foreground=fg,
                     rowheight=int(dim * 2.4))
        st.configure("Treeview.Heading", background=TASTO_FONDO, foreground=TASTO_TESTO,
                     bordercolor=TASTO_BORDO)
        st.map("Treeview.Heading", background=[("active", TASTO_SOPRA)])
        st.map("Treeview", background=[("selected", acc)], foreground=[("selected", "#ffffff")])
        st.configure("Horizontal.TProgressbar", background=t["freq"], troughcolor=campo)
        # cursori: maniglia nel colore d'accento e guida bordata, visibili in ogni tema
        st.configure("Horizontal.TScale", background=TASTO_TESTO, troughcolor=TASTO_FONDO,
                     bordercolor=TASTO_BORDO, lightcolor=TASTO_TESTO, darkcolor="#00a35a",
                     sliderlength=22)
        st.map("Horizontal.TScale", background=[("active", "#5cffaa")])
        st.map("Treeview", background=[("selected", TASTO_BORDO)],
               foreground=[("selected", "#ffffff")])
        st.configure("Cluster.Treeview", background="#000000", fieldbackground="#000000",
                     foreground=TASTO_TESTO, rowheight=int(dim * 2.4), bordercolor=TASTO_BORDO)
        st.map("Cluster.Treeview", background=[("selected", "#1f5a3a")],
               foreground=[("selected", "#ffffff")])
        st.configure("Cluster.Treeview.Heading", background=TASTO_FONDO, foreground=TASTO_TESTO,
                     bordercolor=TASTO_BORDO)
        self.option_add("*TCombobox*Listbox.background", campo)
        self.option_add("*TCombobox*Listbox.foreground", fg)
        self.option_add("*TCombobox*Listbox.selectBackground", acc)
        st.configure("Attivo.TButton", background=t["freq"], foreground="#000000",
                     bordercolor=t["freq"])
        st.map("Attivo.TButton", background=[("active", t["freq"])])
        self._pannello_colori(t)
        if salva:
            self._salva_impostazioni()

    def _tab_cluster(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="DX Cluster")
        cl = ttk.Frame(tab)
        cl.pack(fill="x", pady=4)
        self.btn_cl = ttk.Button(cl, text="Connetti cluster", command=self._toggle_cluster)
        self.btn_cl.pack(side="left", padx=4)
        self.lbl_cl = ttk.Label(cl, text="")
        self.lbl_cl.pack(side="left", padx=8)
        ttk.Button(cl, text="Impostazioni...",
                   command=lambda: self._mostra("impostazioni")).pack(side="right", padx=4)

        filtro = ttk.Frame(tab)
        filtro.pack(fill="x")
        ttk.Label(filtro, text="Banda:").pack(side="left")
        self.v_banda = tk.StringVar(value="Tutte")
        cb_banda = ttk.Combobox(filtro, textvariable=self.v_banda,
                                values=["Tutte"] + list(BANDE), width=8, state="readonly")
        cb_banda.pack(side="left", padx=4)
        cb_banda.bind("<<ComboboxSelected>>", lambda _e: self._rifiltra())
        ttk.Button(filtro, text="Log QSO...", command=self._apri_log_dialog).pack(side="left", padx=8)
        ttk.Button(filtro, text="Spot per SDR++...", command=self._esporta_sdrpp).pack(side="left")
        ttk.Label(filtro, text="Doppio click = sintonia.  Rosso: nuovo paese | "
                  "Giallo: nuovo paese su banda | Grigio: già lavorato").pack(side="left", padx=8)

        cols = ("ora", "freq", "dx", "paese", "commento", "spotter")
        self.tree = ttk.Treeview(tab, columns=cols, show="headings", height=14,
                                 style="Cluster.Treeview")
        for c, t, w in zip(cols, ("Ora Z", "kHz", "DX", "Paese", "Commento", "Spotter"),
                           (55, 80, 100, 170, 280, 100)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w")
        colora_tag_cluster(self.tree)
        self.tree.pack(fill="both", expand=True, pady=4)
        self.tree.bind("<Double-1>", self._sintonizza)

    def _tab_log(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Log QSO")
        bar = ttk.Frame(tab)
        bar.pack(fill="x", pady=4)
        ttk.Button(bar, text="Nuovo QSO...", command=self._apri_log_dialog).pack(side="left", padx=4)
        ttk.Button(bar, text="Esporta ADIF...", command=self._esporta).pack(side="left", padx=4)
        ttk.Button(bar, text="Importa ADIF...", command=self._importa).pack(side="left", padx=4)
        ttk.Button(bar, text="Mappa QSO", command=self._mappa_qso).pack(side="left", padx=4)
        cols = ("ts", "call", "freq", "modo", "rst", "paese", "nome")
        self.tree_log = ttk.Treeview(tab, columns=cols, show="headings")
        for c, t, w in zip(cols, ("UTC", "Nominativo", "kHz", "Modo", "RST", "Paese", "Nome"),
                           (140, 100, 80, 60, 70, 180, 120)):
            self.tree_log.heading(c, text=t)
            self.tree_log.column(c, width=w, anchor="w")
        self.tree_log.pack(fill="both", expand=True)

    def _tab_paesi(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Paesi")
        self.v_paesi = tk.StringVar()
        ttk.Label(tab, textvariable=self.v_paesi, font=("TkDefaultFont", 11, "bold")).pack(
            anchor="w", padx=4, pady=4)
        cols = ("paese",) + tuple(BANDE) + ("tot",)
        cont = ttk.Frame(tab)
        cont.pack(fill="both", expand=True)
        self.tree_paesi = ttk.Treeview(cont, columns=cols, show="headings")
        self.tree_paesi.heading("paese", text="Paese")
        self.tree_paesi.column("paese", width=200, anchor="w")
        for b in BANDE:
            self.tree_paesi.heading(b, text=b)
            self.tree_paesi.column(b, width=48, anchor="center")
        self.tree_paesi.heading("tot", text="QSO")
        self.tree_paesi.column("tot", width=50, anchor="center")
        sb = ttk.Scrollbar(cont, orient="vertical", command=self.tree_paesi.yview)
        self.tree_paesi.configure(yscrollcommand=sb.set)
        self.tree_paesi.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        riga = ttk.Frame(tab)
        riga.pack(anchor="w", padx=4, pady=(0, 4))
        ttk.Button(riga, text="Scegli cty.dat...", command=self._scegli_cty).pack(side="left")
        ttk.Button(riga, text="Importa ADIF (WSJT-X, altri log)...",
                   command=self._importa).pack(side="left", padx=8)
        ttk.Button(riga, text="Mappa QSO", command=self._mappa_qso).pack(side="left")
        self._info_paesi()

    def _info_paesi(self, tab=None):
        if self.cty:
            return False
        motivo = f"  Errore: {self.cty_err}" if self.cty_err else ""
        self.v_paesi.set("Serve cty.dat (da country-files.com, \"Big CTY\") in questa cartella:\n"
                         f"{QUI}{motivo}\nOppure premi \"Scegli cty.dat...\" e indicalo tu.")
        return True

    def _scegli_cty(self):
        path = filedialog.askopenfilename(
            title="Dov'è cty.dat?", filetypes=[("cty.dat o zip", "*.dat *.DAT *.txt *.zip"),
                                                 ("Tutti i file", "*.*")])
        if not path:
            return
        try:
            cty = Cty.da_file(path)
        except (OSError, ValueError) as e:
            messagebox.showerror("Paesi", f"Non riesco a leggere il file:\n{e}")
            return
        if not cty.prefissi:
            messagebox.showerror("Paesi", "Questo file non è un cty.dat (non contiene prefissi).")
            return
        try:                                     # copia accanto al programma per le prossime volte
            if not path.lower().endswith(".zip"):
                import shutil
                if os.path.normcase(os.path.abspath(path)) != os.path.normcase(CTY_PATH):
                    shutil.copyfile(path, CTY_PATH)
        except OSError:
            pass
        self.cty, self.cty_err = cty, ""
        n = self.log.completa_paesi(cty)
        self._ricarica_log()
        self._ricolora()
        self.v_status.set(f"cty.dat caricato ({len(cty.prefissi)} prefissi): "
                          f"paese assegnato a {n} QSO già nel log")

    def _ricarica_paesi(self):
        tab = self.log.tabella_paesi()
        self.tree_paesi.delete(*self.tree_paesi.get_children())
        for paese in sorted(tab):
            bande = tab[paese]
            celle = [str(bande[b]) if b in bande else "" for b in BANDE]
            self.tree_paesi.insert("", "end",
                                   values=(paese, *celle, sum(bande.values())))
        if self.cty:
            n_pb = sum(len(v) for v in tab.values())
            n_qso = self.log.db.execute("SELECT COUNT(*) FROM qso").fetchone()[0]
            if n_qso == 0:
                self.v_paesi.set("Nessun QSO nel Log di questo programma: i paesi si contano dai "
                                 "QSO salvati qui (o importati da un file ADIF).")
            else:
                self.v_paesi.set(f"Paesi lavorati: {len(tab)}    Paesi-banda: {n_pb}    "
                                 f"QSO nel log: {n_qso}    (il numero è quanti QSO)")
        else:
            self._info_paesi()

    # ---- waterfall audio
    def _tab_waterfall(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Waterfall")

        r1 = ttk.Frame(tab)
        r1.pack(fill="x", pady=4)
        dispositivi = audio_input_devices()
        self.v_audio = tk.StringVar(value=dispositivi[0] if dispositivi else "")
        ttk.Label(r1, text="Ingresso audio").pack(side="left", padx=4)
        ttk.Combobox(r1, textvariable=self.v_audio, values=dispositivi,
                     width=38).pack(side="left")
        self.btn_wf = ttk.Button(r1, text="Avvia audio", command=self._wf_toggle)
        self.btn_wf.pack(side="left", padx=8)
        ttk.Label(r1, text="Banda (Hz)").pack(side="left", padx=4)
        self.v_fmax = tk.StringVar(value="3000")
        cb = ttk.Combobox(r1, textvariable=self.v_fmax, width=6, state="readonly",
                          values=["2000", "3000", "4000", "6000"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", self._wf_cambia_banda)

        r2 = ttk.Frame(tab)
        r2.pack(fill="x", pady=2)
        self.v_auto = tk.BooleanVar(value=True)
        self.v_liv = tk.DoubleVar(value=-90.0)
        self.v_rng = tk.DoubleVar(value=50.0)
        ttk.Checkbutton(r2, text="Livello automatico", variable=self.v_auto).pack(side="left", padx=4)
        ttk.Label(r2, text="Livello (dB)").pack(side="left", padx=4)
        ttk.Scale(r2, from_=-120, to=-20, variable=self.v_liv, length=130).pack(side="left")
        ttk.Label(r2, text="Contrasto (dB)").pack(side="left", padx=4)
        ttk.Scale(r2, from_=20, to=80, variable=self.v_rng, length=130).pack(side="left")

        self.cv_wf = tk.Canvas(tab, width=WF_W, height=WF_H + WF_SCALA,
                               bg="black", highlightthickness=0)
        self.cv_wf.pack(pady=4)
        self.wf_item = self.cv_wf.create_image(0, WF_SCALA, anchor="nw")
        self.cv_wf.bind("<Button-1>", self._wf_click)
        self.cv_wf.bind("<Double-1>", self._wf_doppio_click)
        self.v_wf_info = tk.StringVar(
            value=f"Click = frequenza del segnale.  Doppio click = centra il segnale a {WF_PITCH} Hz.")
        if not AUDIO_OK:
            self.v_wf_info.set("Per il waterfall installa: pip install numpy sounddevice")
        ttk.Label(tab, textvariable=self.v_wf_info).pack(anchor="w", padx=4)
        self._wf_disegna_scala()

    # ---- scope (scansione via CAT)
    SC_W, SC_H = 780, 300
    SC_L, SC_R, SC_T, SC_B = 40, 10, 40, 20     # margini: asse S, destra, spot, asse kHz

    def _tab_scope(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Scope")
        r1 = ttk.Frame(tab)
        r1.pack(fill="x", pady=4)
        self.v_sc_da = tk.StringVar(value="14000")
        self.v_sc_a = tk.StringVar(value="14100")
        self.v_sc_passo = tk.StringVar(value="500")
        self.v_sc_attesa = tk.StringVar(value="100")
        self.v_sc_ripeti = tk.BooleanVar(value=False)
        ttk.Label(r1, text="Da kHz").pack(side="left", padx=(4, 2))
        ttk.Entry(r1, textvariable=self.v_sc_da, width=9).pack(side="left")
        ttk.Label(r1, text="A kHz").pack(side="left", padx=(8, 2))
        ttk.Entry(r1, textvariable=self.v_sc_a, width=9).pack(side="left")
        ttk.Label(r1, text="Passo Hz").pack(side="left", padx=(8, 2))
        ttk.Combobox(r1, textvariable=self.v_sc_passo, width=5, state="readonly",
                     values=["100", "250", "500", "1000", "2500"]).pack(side="left")
        ttk.Label(r1, text="Attesa ms").pack(side="left", padx=(8, 2))
        ttk.Combobox(r1, textvariable=self.v_sc_attesa, width=4, state="readonly",
                     values=["50", "100", "150", "250"]).pack(side="left")
        ttk.Checkbutton(r1, text="Ripeti", variable=self.v_sc_ripeti).pack(side="left", padx=8)
        self.btn_scope = ttk.Button(r1, text="Avvia scansione", command=self._scope_toggle)
        self.btn_scope.pack(side="left", padx=4)

        r2 = ttk.Frame(tab)
        r2.pack(fill="x")
        ttk.Button(r2, text="Banda attuale", command=self._scope_banda).pack(side="left", padx=4)
        ttk.Button(r2, text="±25 kHz dalla frequenza",
                   command=self._scope_intorno).pack(side="left", padx=4)
        ttk.Label(r2, text="Click sul grafico = sintonia.  Grigio = scansione precedente.  "
                  "In alto gli spot del cluster.").pack(side="left", padx=8)

        self.cv_sc = tk.Canvas(tab, width=self.SC_W, height=self.SC_H, bg="black",
                               highlightthickness=0)
        self.cv_sc.pack(pady=4)
        self.cv_sc.bind("<Button-1>", self._scope_click)
        self.cv_sc.bind("<Motion>", self._scope_hover)
        self.v_sc_info = tk.StringVar(
            value="Durante la scansione la radio salta di frequenza: non si ascolta e il PTT è bloccato.")
        ttk.Label(tab, textvariable=self.v_sc_info).pack(anchor="w", padx=4)

    def _scope_banda(self):
        b = banda_di(self.hz / 1000) if self.hz else "?"
        if b == "?":
            self.v_sc_info.set("Frequenza attuale fuori dalle bande note (o radio non connessa).")
            return
        a, z = BANDE[b]
        self.v_sc_da.set(str(a))
        self.v_sc_a.set(str(z))

    def _scope_intorno(self):
        if not self.hz:
            self.v_sc_info.set("Connetti prima la radio.")
            return
        k = self.hz / 1000
        self.v_sc_da.set(f"{k - 25:.1f}")
        self.v_sc_a.set(f"{k + 25:.1f}")

    def _scope_toggle(self):
        if self.sweeping:
            self.scope_fermato = True
            if self.radio:
                self.radio.ferma_sweep()
            self.v_sc_info.set("Interruzione...")
            return
        self.scope_fermato = False
        self._scope_avvia()

    def _scope_avvia(self):
        if not self.radio:
            self.v_sc_info.set("Connetti prima la radio.")
            return
        if self.tx:
            self.v_sc_info.set("Non si può scansionare mentre trasmetti.")
            return
        try:
            da = float(self.v_sc_da.get().replace(",", ".")) * 1000
            a = float(self.v_sc_a.get().replace(",", ".")) * 1000
            passo = int(self.v_sc_passo.get())
            attesa = int(self.v_sc_attesa.get()) / 1000
        except ValueError:
            self.v_sc_info.set("Valori non validi.")
            return
        if not (30_000 <= da < a <= 60_000_000):
            self.v_sc_info.set("Intervallo non valido: 'Da' deve essere minore di 'A'.")
            return
        n = int((a - da) // passo) + 1
        if n > 2000:
            self.v_sc_info.set(f"Troppi punti ({n}): restringi l'intervallo o aumenta il passo.")
            return
        if self.scope_range != (da, a):
            self.scope_prec = []
        self.scope_range = (da, a)
        self.scope_corr = []
        self.sweeping = True
        self.btn_scope.config(text="Ferma")
        stima = n * (attesa + 0.07)
        self.v_sc_info.set(f"Scansione di {n} punti, circa {stima:.0f} s...")
        self.radio.sweep(da, a, passo, attesa)
        self._scope_disegna()

    def _scope_fine(self, punti):
        self.sweeping = False
        self.btn_scope.config(text="Avvia scansione")
        self.scope_corr = punti
        if punti:
            f, s = max(punti, key=lambda p: p[1])
            self.v_sc_info.set(f"Fatto: {len(punti)} punti. Segnale più forte {f / 1000:.1f} kHz "
                               f"(S-meter {s}).")
        self._scope_disegna()
        if self.v_sc_ripeti.get() and not self.scope_fermato and self.radio:
            self.scope_prec = punti
            self.after(300, lambda: self.sweeping or self.scope_fermato or self._scope_avvia())

    def _scope_x(self, hz):
        da, a = self.scope_range
        return self.SC_L + (hz - da) / (a - da) * (self.SC_W - self.SC_L - self.SC_R)

    def _scope_y(self, s):
        alto = self.SC_H - self.SC_T - self.SC_B
        return self.SC_T + (1 - min(max(s, 0), 255) / 255) * alto

    def _scope_hz_da_x(self, x):
        da, a = self.scope_range
        larg = self.SC_W - self.SC_L - self.SC_R
        return da + min(max(x - self.SC_L, 0), larg) / larg * (a - da)

    def _scope_disegna(self):
        cv = self.cv_sc
        cv.delete("all")
        if not self.scope_range:
            return
        da, a = self.scope_range
        base = self._scope_y(0)
        griglia, testo = "#333333", "#bbbbbb"
        for s in (0, 64, 128, 192, 255):                         # asse S-meter
            y = self._scope_y(s)
            cv.create_line(self.SC_L, y, self.SC_W - self.SC_R, y, fill=griglia)
            cv.create_text(self.SC_L - 4, y, text=str(s), anchor="e", fill=testo)
        campo_khz = (a - da) / 1000                              # asse kHz
        tacca = next((t for t in (1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000)
                      if campo_khz / t <= 10), 2000)
        k = math.ceil(da / 1000 / tacca) * tacca
        while k * 1000 <= a:
            x = self._scope_x(k * 1000)
            cv.create_line(x, self.SC_T, x, base, fill=griglia)
            cv.create_text(x, base + 3, text=f"{k:g}", anchor="n", fill=testo)
            k += tacca
        if len(self.scope_prec) > 1:                             # scansione precedente
            pts = []
            for f, s in self.scope_prec:
                pts += [self._scope_x(f), self._scope_y(s)]
            cv.create_line(*pts, fill="#666666")
        colore = TEMI.get(self.v_tema.get(), TEMI["Scuro"])["freq"]
        larg = max(1, (self.SC_W - self.SC_L - self.SC_R) / max(1, (a - da) / int(self.v_sc_passo.get())))
        for f, s in self.scope_corr:                             # scansione attuale
            x = self._scope_x(f)
            cv.create_rectangle(x - larg / 2, self._scope_y(s), x + larg / 2, base,
                                fill=colore, outline="")
        if self.hz and da <= self.hz <= a and not self.sweeping:  # frequenza della radio
            x = self._scope_x(self.hz)
            cv.create_line(x, self.SC_T, x, base, fill="#ff4040", dash=(4, 2))
        riga = 0                                                 # spot del cluster
        for _ora, khz, dx, _c, _sp in reversed(self.spots):
            if da <= khz * 1000 <= a:
                x = self._scope_x(khz * 1000)
                y = 4 + (riga % 3) * 11
                cv.create_line(x, y + 10, x, self.SC_T, fill="#ffcc00")
                cv.create_text(x, y, text=dx, anchor="n", fill="#ffcc00",
                               font=("TkDefaultFont", 7))
                riga += 1

    def _scope_click(self, evt):
        if not self.scope_range:
            return
        if self.sweeping:
            self.v_sc_info.set("Aspetta la fine della scansione (o premi Ferma).")
            return
        if not self.radio:
            self.v_sc_info.set("Connetti prima la radio.")
            return
        hz = round(self._scope_hz_da_x(evt.x) / 10) * 10
        self._imposta_freq(hz)
        self.v_sc_info.set(f"Sintonizzato a {hz / 1000:.2f} kHz")
        self._scope_disegna()

    def _scope_hover(self, evt):
        if not self.scope_range or self.sweeping:
            return
        hz = self._scope_hz_da_x(evt.x)
        testo = f"{hz / 1000:.2f} kHz"
        if self.scope_corr:
            f, s = min(self.scope_corr, key=lambda p: abs(p[0] - hz))
            testo += f"   S-meter {s}"
        self.v_sc_info.set(testo)

    # ---- panadapter con RTL-SDR (rtl_tcp)
    def _tab_panadapter(self, nb):
        tab = ttk.Frame(nb)
        self.tab_pa = tab
        nb.add(tab, text="Panadapter")
        r1 = ttk.Frame(tab)
        r1.pack(fill="x", pady=(4, 2))
        self.v_pa_sr = tk.StringVar(value="1024000")
        self.btn_pa = ttk.Button(r1, text="Connetti SDR", command=self._pa_toggle)
        self.btn_pa.pack(side="left", padx=4)
        self.lbl_pa_cfg = ttk.Label(r1, text="")
        self.lbl_pa_cfg.pack(side="left", padx=8)
        ttk.Button(r1, text="Impostazioni...",
                   command=lambda: self._mostra("impostazioni")).pack(side="right", padx=4)
        ttk.Label(r1, text="Campion.").pack(side="left", padx=(6, 2))
        cb = ttk.Combobox(r1, textvariable=self.v_pa_sr, width=8, state="readonly",
                          values=["1024000", "2048000", "2400000"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._pa_configura())

        r2 = ttk.Frame(tab)
        r2.pack(fill="x", pady=2)
        self.v_pa_span = tk.StringVar(value="100")
        self.v_pa_gain = tk.StringVar(value="Auto")
        self.v_pa_ppm = tk.StringVar(value="0")
        self.v_pa_centra = tk.BooleanVar(value=True)
        self.pa_cal = False                 # Calibra: il prossimo click corregge, non sintonizza
        self.v_pa_inv = tk.BooleanVar(value=False)
        self.v_pa_auto = tk.BooleanVar(value=True)
        self.v_pa_rng = tk.DoubleVar(value=40.0)
        ttk.Label(r2, text="Larghezza kHz").pack(side="left", padx=(4, 2))
        cb = ttk.Combobox(r2, textvariable=self.v_pa_span, width=5, state="readonly",
                          values=["25", "50", "100", "200", "400", "800", "1600"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._pa_azzera_finestra())
        ttk.Label(r2, text="Guadagno dB").pack(side="left", padx=(8, 2))
        cb = ttk.Combobox(r2, textvariable=self.v_pa_gain, width=5, state="readonly",
                          values=["Auto", "0", "10", "20", "30", "40", "49.6"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._pa_configura())
        ttk.Label(r2, text="PPM").pack(side="left", padx=(8, 2))
        e = ttk.Entry(r2, textvariable=self.v_pa_ppm, width=4)
        e.pack(side="left")
        e.bind("<Return>", lambda _e: self._pa_configura())
        ttk.Checkbutton(r2, text="Inverti", variable=self.v_pa_inv).pack(side="left", padx=6)
        ttk.Checkbutton(r2, text="Livello auto", variable=self.v_pa_auto).pack(side="left", padx=4)
        r3 = ttk.Frame(tab)
        r3.pack(fill="x", pady=2)
        ttk.Label(r3, text="Correzione Hz").pack(side="left", padx=(4, 2))
        ttk.Entry(r3, textvariable=self.v_pa_off, width=7).pack(side="left")
        self.btn_cal = ttk.Button(r3, text="Calibra...", command=self._pa_calibra)
        self.btn_cal.pack(side="left", padx=6)
        ttk.Checkbutton(r3, text="Click: segnale al centro della banda passante (SSB e digitali)",
                        variable=self.v_pa_centra).pack(side="left", padx=8)
        ttk.Checkbutton(r3, text="Banda larga", variable=self.v_pa_largo,
                        command=self._pa_cambia_largo).pack(side="left", padx=8)
        ttk.Label(r2, text="Contrasto").pack(side="left", padx=(4, 2))
        ttk.Scale(r2, from_=15, to=80, variable=self.v_pa_rng, length=100).pack(side="left")

        alto = PA_TOP + PA_SPEC + PA_SCALA + PA_WF
        riga_pa = ttk.Frame(tab)
        riga_pa.pack(pady=2, fill="x")
        self.cv_pa = tk.Canvas(riga_pa, width=PA_W, height=alto, bg="black", highlightthickness=0)
        self.cv_pa.pack(side="left")
        self._pannello_spot(riga_pa, alto)
        self._pannello_comandi(tab)
        self.pa_item = self.cv_pa.create_image(0, PA_TOP + PA_SPEC + PA_SCALA, anchor="nw")
        self.cv_pa.bind("<Button-1>", self._pa_click)
        self.cv_pa.bind("<Motion>", self._pa_hover)
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.cv_pa.bind(ev, self._rotella)
        self.v_pa_info = tk.StringVar(
            value="Avvia rtl_tcp sul PC (es. rtl_tcp -a 127.0.0.1) e premi \"Connetti SDR\". "
                  "Click = sintonia, rotella = passo.")
        if not NP_OK:
            self.v_pa_info.set("Per il panadapter installa numpy:  pip install numpy")
        ttk.Label(tab, textvariable=self.v_pa_info).pack(anchor="w", padx=4)

    def _in_tx(self):
        return self.tx or self.tx_radio

    def _pa_controllo_tx(self):
        """In trasmissione il panadapter si ferma (e rtl_tcp si chiude); in ricezione riparte."""
        if self._in_tx():
            if isinstance(self.pa, FcdClient):
                return                  # FUNcube: resta aperto (lo protegge lo switch)
            if self.pa and not self.pa_pausa:
                self.pa_pausa = True
                self._pa_ferma("SDR in pausa durante la trasmissione (riparte in ricezione)")
        elif self.pa_pausa and self.pa is None and not self.pa_riavvio_job:
            self.pa_pausa = False
            self._pa_toggle(riavvio=True)

    def _pa_dopo_errore(self, msg):
        """Un attimo dopo un errore: se si stava trasmettendo è una pausa, altrimenti riavvio."""
        self.pa_riavvio_job = None
        if self._in_tx():
            self.pa_pausa = True
            self.v_status.set("SDR in pausa durante la trasmissione (riparte in ricezione)")
            return
        ora = time.time()
        self.pa_riavvii = [t for t in self.pa_riavvii if ora - t < 120]
        if len(self.pa_riavvii) < 3:
            self.pa_riavvii.append(ora)
            self.v_status.set(f"Errore SDR: {msg}  -  riavvio automatico "
                              f"({len(self.pa_riavvii)} di 3)...")
            self.pa_riavvio_job = self.after(1000, self._pa_riavvia)

    def _pa_riavvia(self):
        self.pa_riavvio_job = None
        if self.pa is None:
            self._pa_toggle(riavvio=True)

    def _pa_toggle(self, riavvio=False):
        if self.pa_riavvio_job:              # l'utente ha premuto SDR: niente riavvio automatico
            self.after_cancel(self.pa_riavvio_job)
            self.pa_riavvio_job = None
            self.pa_pausa = False
            self.v_status.set("Riavvio automatico di rtl_tcp annullato")
            return
        self.pa_mostra = not riavvio        # a collegamento riuscito apre la finestra Spettro
        if not riavvio:
            self.pa_riavvii = []
            self.pa_pausa = False
        if self.pa:
            self._pa_ferma("SDR disconnesso")
            return
        if not NP_OK:
            messagebox.showinfo("Panadapter", "Installa numpy:\npip install numpy")
            return
        try:
            porta = int(self.v_pa_porta.get())
        except ValueError:
            messagebox.showwarning("Panadapter", "Porta non valida.")
            return
        if usa_funcube(self.v_pa_hf.get()):
            self.pa = FcdClient(self.q, precedente=getattr(self, "fcd_vecchio", None),
                                attesa=15.0 if riavvio else 0.0)
            self.fcd_vecchio = None
            self.pa.start()
            self.after(8000 + int(self.pa.attesa * 1000), lambda c=self.pa: self._fcd_controlla(c))
            self.btn_pa.config(text="Disconnetti SDR")
            self.v_pa_info.set("Apertura del FUNcube...")
            self.v_status.set("Apertura del FUNcube...")
            return
        host = self.v_pa_host.get().strip() or "127.0.0.1"
        exe, proc, attesa = self.v_rtl_exe.get().strip(), None, 0.0
        if exe and host in ("127.0.0.1", "localhost") and not porta_occupata(porta):
            if not os.path.isfile(exe):
                messagebox.showwarning("Panadapter", f"rtl_tcp non trovato:\n{exe}\n\n"
                                       "Controlla il percorso in Impostazioni.")
                return
            try:
                proc = RtlTcpProcesso(exe, "127.0.0.1", porta, self.q)
            except OSError as e:
                messagebox.showerror("Panadapter", f"Non riesco ad avviare rtl_tcp:\n{e}")
                return
            self.rtl_proc, attesa = proc, 12.0
        self.pa = RtlTcpClient(host, porta, self.q, processo=proc, attesa=attesa)
        self.pa.start()
        self.btn_pa.config(text="Disconnetti SDR")
        testo = "Avvio di rtl_tcp..." if proc else "Connessione a rtl_tcp..."
        self.v_pa_info.set(testo)
        self.v_status.set(testo)

    def _pa_ferma(self, msg):
        if self.pa_job:
            self.after_cancel(self.pa_job)
            self.pa_job = None
        if self.pa:
            self.pa.stop()
            if isinstance(self.pa, FcdClient):
                self.fcd_vecchio = self.pa      # il prossimo aspetta che si chiuda
            self.pa = None
        if self.rtl_proc:
            self.rtl_proc.ferma()
            self.rtl_proc = None
        self.btn_pa.config(text="Connetti SDR")
        self.v_pa_info.set(msg)
        self.v_status.set(msg)

    def _pa_conv_hz(self):
        if self.v_pa_hf.get().startswith("Upconverter"):
            try:
                return float(self.v_pa_conv.get().replace(",", ".")) * 1e6
            except ValueError:
                return 0.0
        return 0.0

    def _pa_configura(self):
        """Invia a rtl_tcp campionamento, modo HF, guadagno e correzione."""
        if not self.pa:
            return
        self.pa_sr = self.pa.sr if isinstance(self.pa, FcdClient) else int(self.v_pa_sr.get())
        self.pa.comando(RTL_RATE, self.pa_sr)
        self.pa.comando(RTL_DIRECT, 2 if self.v_pa_hf.get().startswith("V3") else 0)
        self.pa.comando(RTL_AGC, 0)
        if self.v_pa_gain.get() == "Auto":
            self.pa.comando(RTL_GAIN_MODO, 0)
        else:
            self.pa.comando(RTL_GAIN_MODO, 1)
            self.pa.comando(RTL_GAIN, round(float(self.v_pa_gain.get()) * 10))
        try:
            self.pa.comando(RTL_PPM, int(self.v_pa_ppm.get()))
        except ValueError:
            pass
        self.pa_sdr = None          # risintonizza al prossimo giro
        self._pa_azzera_finestra()

    def _pa_azzera_finestra(self):
        self.pa_wc = None
        self.pa_floor = None
        if NP_OK:
            self.pa_img[:] = 0

    def _pa_finestra(self):
        """Larghezza (limitata dal campionamento) ed estremi della finestra visualizzata."""
        limite = (PA_LARGO_SPAN if self._pa_largo() else 0.42) * self.pa_sr
        span = min(float(self.v_pa_span.get()) * 1000, limite)
        rf = self.hz or self.pa_wc or 14_100_000
        if self.pa_wc is None or abs(rf - self.pa_wc) > 0.4 * span:   # segue la radio a pagine
            self.pa_wc = rf
            self.pa_floor = None
            self.pa_img[:] = 0
        return span, self.pa_wc - span / 2, self.pa_wc + span / 2

    def _pa_tick(self):
        try:
            self._pa_tick_giro()
        except Exception:
            import sys
            self.report_callback_exception(*sys.exc_info())
            if self.pa and not self.pa_job:
                self.pa_job = self.after(1000, self._pa_tick)

    def _pa_tick_giro(self):
        self.pa_job = None
        if not self.pa:
            return
        sr = self.pa_sr
        span, f_lo, f_hi = self._pa_finestra()
        c = self.pa_sdr                    # il DC dell'SDR deve stare fuori dalla finestra
        largo = self._pa_largo()
        if largo:                          # banda larga: il DC sta dentro, un po' a lato del centro
            voluto = self.pa_wc + PA_LARGO_DC * sr
            if c is None or abs(c - voluto) > 1:
                c = voluto
                self.pa_sdr = c
                self.pa.comando(RTL_FREQ, c + self._pa_conv_hz())
                self.pa_salta = time.time() + 0.25
        elif (c is None or f_lo < c - 0.45 * sr - 100 or f_hi > c + 0.45 * sr + 100
                or f_lo - 3000 < c < f_hi + 3000):
            margine = max(5000.0, min(0.1 * sr, 0.45 * sr - span))
            c = f_hi + margine
            self.pa_sdr = c
            self.pa.comando(RTL_FREQ, c + self._pa_conv_hz())
            self.pa_salta = time.time() + 0.25
        raw = self.pa.campioni()
        if raw is not None and time.time() >= self.pa_salta:
            riga = pa_spettro(raw, c + self._pa_offset(), sr, f_lo, f_hi, PA_W,
                              self.v_pa_inv.get())
            if riga is not None:
                if largo:
                    riga = copri_dc(riga, c + self._pa_offset(), f_lo, f_hi)
                self._pa_disegna(riga, span, f_lo, f_hi)
        self.pa_job = self.after(100, self._pa_tick)

    def _pa_largo(self):
        """Banda larga: si usa quasi tutto il campionamento, col DC dentro (coperto)."""
        return self.pa is not None and bool(self.v_pa_largo.get())

    def _pa_cambia_largo(self):
        self.pa_sdr = None              # risintonizza al prossimo giro
        self._pa_azzera_finestra()
        self._salva_impostazioni()

    def _pa_x(self, hz, f_lo, f_hi):
        return (hz - f_lo) / (f_hi - f_lo) * (PA_W - 1)

    def _pa_disegna(self, riga, span, f_lo, f_hi):
        self.pa_riga = (riga, f_lo, f_hi)
        if self.v_pa_auto.get():
            p = float(np.percentile(riga, 25))
            self.pa_floor = p if self.pa_floor is None else 0.9 * self.pa_floor + 0.1 * p
        elif self.pa_floor is None:
            self.pa_floor = float(np.percentile(riga, 25))
        lo, rng = self.pa_floor, max(self.v_pa_rng.get(), 1.0)
        self.pa_img[1:] = self.pa_img[:-1]
        self.pa_img[0] = colora(riga, lo + 3, rng)
        ppm = b"P6 %d %d 255\n" % (PA_W, PA_WF) + self.pa_img.tobytes()
        self.pa_photo = tk.PhotoImage(data=ppm, format="PPM")
        cv = self.cv_pa
        cv.itemconfig(self.pa_item, image=self.pa_photo)
        cv.delete("dyn")
        base = PA_TOP + PA_SPEC
        liv = np.clip((riga - (lo - 5)) / (rng + 20), 0, 1)
        ys = base - liv * (PA_SPEC - 2)
        punti = [0, base]
        for x, y in enumerate(ys):
            punti += [x, float(y)]
        punti += [PA_W - 1, base]
        colore = TEMI.get(self.v_tema.get(), TEMI["Scuro"])["freq"]
        banda_passante = None
        if self.hz and f_lo <= self.hz <= f_hi:                 # banda passante DIETRO lo spettro
            a, b = PA_BANDA_PASSANTE.get(self.modo, (-1500, 1500))
            x1, x2 = self._pa_x(self.hz + a, f_lo, f_hi), self._pa_x(self.hz + b, f_lo, f_hi)
            x2 = max(x2, x1 + 3)
            banda_passante = (x1, x2)
            cv.create_rectangle(x1, PA_TOP, x2, base, fill="#1b3a5c", outline="", tags="dyn")
        cv.create_polygon(*punti, fill="#123a2a", outline=colore, tags="dyn")
        tacca = passo_tacche(span / 1000)                       # asse kHz
        k = math.ceil(f_lo / 1000 / tacca) * tacca
        while k * 1000 <= f_hi:
            x = self._pa_x(k * 1000, f_lo, f_hi)
            cv.create_line(x, base, x, base + 5, fill="#bbbbbb", tags="dyn")
            cv.create_text(x, base + 4, text=f"{k:g}", anchor="n", fill="#bbbbbb",
                           font=("TkDefaultFont", 8), tags="dyn")
            k += tacca
        if banda_passante:                                      # frequenza della radio
            x1, x2 = banda_passante
            fondo_wf = base + PA_SCALA + PA_WF
            for xb in (x1, x2):                                 # bordi della banda passante
                cv.create_line(xb, PA_TOP, xb, base, fill="#4f86c6", tags="dyn")
                cv.create_line(xb, base + PA_SCALA, xb, fondo_wf, fill="#4f86c6",
                               dash=(2, 4), tags="dyn")
            x = self._pa_x(self.hz, f_lo, f_hi)
            rosso = "#ff3b2f"
            cv.create_line(x, PA_TOP, x, base, fill=rosso, width=2, tags="dyn")
            cv.create_line(x, base + PA_SCALA, x, fondo_wf, fill=rosso, dash=(4, 3), tags="dyn")
            cv.create_polygon(x - 6, PA_TOP, x + 6, PA_TOP, x, PA_TOP + 8, fill=rosso,
                              outline="", tags="dyn")
            mhz, resto = divmod(int(self.hz), 1_000_000)
            testo = f"{mhz}.{resto // 1000:03d},{(resto % 1000) // 10:02d}  {self.modo or ''}".strip()
            lato_dx = x < PA_W - 130                            # l'etichetta sta dal lato libero
            tx = x + 9 if lato_dx else x - 9
            et = cv.create_text(tx, PA_TOP + 3, text=testo, anchor="nw" if lato_dx else "ne",
                                fill="#ffffff", font=("TkDefaultFont", 9, "bold"), tags="dyn")
            bx = cv.bbox(et)
            if bx:
                sfondo = cv.create_rectangle(bx[0] - 3, bx[1] - 1, bx[2] + 3, bx[3] + 1,
                                             fill="#7a1410", outline=rosso, tags="dyn")
                cv.tag_lower(sfondo, et)
        ultimi = {dx: sp[1] for dx, sp in self._spot_recenti().items()}   # spot del cluster
        riga_spot = 0
        for dx, khz in sorted(ultimi.items(), key=lambda v: v[1]):
            if f_lo <= khz * 1000 <= f_hi:
                colore = SPOT_COLORE.get(self._stato_spot(dx, khz), "#ffcc00")
                x = self._pa_x(khz * 1000, f_lo, f_hi)
                y = 2 + (riga_spot % 2) * 12
                cv.create_line(x, y + 11, x, PA_TOP + 8, fill=colore, tags="dyn")
                cv.create_text(min(max(x, 18), PA_W - 18), y, text=dx, anchor="n", fill=colore,
                               font=("TkDefaultFont", 7), tags="dyn")
                riga_spot += 1

    def _pa_hz_da_x(self, x):
        if not self.pa_riga:
            return None
        _r, f_lo, f_hi = self.pa_riga
        return f_lo + min(max(x, 0), PA_W - 1) / (PA_W - 1) * (f_hi - f_lo)

    def _pa_offset(self):
        try:
            return float(self.v_pa_off.get().replace(",", "."))
        except ValueError:
            return 0.0

    def _pa_calibra(self):
        if self.pa_cal:
            self.pa_cal = False
            self.btn_cal.config(text="Calibra...")
            self.v_pa_info.set("Calibrazione annullata.")
            return
        if not (self.radio and self.hz and self.pa_job):
            self.v_pa_info.set("Per calibrare servono radio e SDR collegati.")
            return
        self.pa_cal = True
        self.btn_cal.config(text="Annulla")
        self.v_pa_info.set("CALIBRA: sintonizza la radio in AM o CW esattamente su una portante "
                           "(es. stazione broadcast), poi clicca il suo picco nello spettro.")

    def _pa_click(self, evt):
        hz = self._pa_hz_da_x(evt.x)
        if hz is None:
            return
        if self.pa_cal:                       # il picco cliccato è la frequenza della radio
            self.pa_cal = False
            self.btn_cal.config(text="Calibra...")
            nuova = round((self._pa_offset() + self.hz - hz) / 10) * 10
            self.v_pa_off.set(str(int(nuova)))
            self._salva_impostazioni()
            self.pa_floor = None
            self.v_pa_info.set(f"Calibrato: correzione {int(nuova):+d} Hz (salvata).")
            return
        if not self.radio:
            self.v_pa_info.set("Connetti la radio per sintonizzare con un click.")
        elif self.tx or self.sweeping:
            self.v_pa_info.set("Non ora: trasmissione o scansione dello Scope in corso.")
        else:
            spost = 0
            if self.v_pa_centra.get():        # il punto cliccato va al centro della banda passante
                spost = {"USB": -1500, "PKT-U": -1500, "RTTY-U": -1500,
                         "LSB": 1500, "PKT-L": 1500}.get(self.modo, 0)
            dial = round((hz + spost) / 10) * 10
            self._imposta_freq(dial)
            self.v_pa_info.set(f"Sintonizzato a {dial / 1000:.2f} kHz"
                               + (f"  (segnale a {hz / 1000:.2f} kHz, al centro della banda passante)"
                                  if spost else ""))

    def _pa_hover(self, evt):
        hz = self._pa_hz_da_x(evt.x)
        if hz is not None:
            riga = self.pa_riga[0]
            db = riga[min(max(int(evt.x), 0), len(riga) - 1)]
            self.v_pa_info.set(f"{hz / 1000:.2f} kHz   {db:.0f} dB")

    def _pa_evento(self, tipo, dato):
        if tipo == "sdr_ok" and dato[0] is self.pa:
            self.v_pa_info.set(f"SDR connesso (tuner {dato[1]})")
            self.v_status.set(f"SDR connesso ({dato[1]}): lo spettro è nella finestra Spettro > Panadapter")
            if getattr(self, "pa_mostra", False):
                self.pa_mostra = False
                self._mostra("spettro")
                self.nb_spettro.select(self.tab_pa)
            self._pa_configura()
            if not self.pa_job:
                self._pa_tick()
        elif tipo == "sdr_err" and dato[0] is self.pa:
            msg, funzionava = dato[1], dato[2]
            fcd = isinstance(self.pa, FcdClient)
            avviato_da_noi = self.rtl_proc is not None or fcd
            consiglio = ("" if avviato_da_noi or "fermato" in msg else
                         "  - rtl_tcp non risponde: avvialo, o fallo avviare al programma "
                         "(Impostazioni > rtl_tcp.exe)")
            self._pa_ferma(f"Errore SDR: {msg}{consiglio}")
            if fcd and "manca la libreria" in msg:
                self.after(100, self._offri_librerie_fcd)
            elif avviato_da_noi and funzionava:
                self.pa_riavvio_job = self.after(1000, lambda: self._pa_dopo_errore(msg))
        elif tipo == "sdr_chiuso" and dato is self.pa:
            if isinstance(self.pa, FcdClient):
                self._pa_ferma("FUNcube chiuso")
            elif self.rtl_proc and not self.rtl_proc.vivo():
                self._pa_ferma(f"rtl_tcp si è fermato: {self.rtl_proc.ultime()}")
            else:
                self._pa_ferma("rtl_tcp ha chiuso la connessione")
        elif tipo == "sdr_pip":
            ok, testo = dato
            self.v_pa_info.set(testo)
            self.v_status.set(testo)
            if ok:
                messagebox.showinfo("FUNcube", "Librerie installate.\n\n"
                                    "Chiudi e riapri il programma, poi premi \"Connetti SDR\".")
            else:
                messagebox.showerror("FUNcube", "Installazione non riuscita:\n\n" + testo)
        elif tipo == "sdr_log" and dato[0] is self.rtl_proc:
            self.v_status.set(f"rtl_tcp: {dato[1]}")
            if not self.pa_job:
                self.v_pa_info.set(f"rtl_tcp: {dato[1]}")

    def _fcd_controlla(self, client):
        """Se dopo 8 secondi il FUNcube non è ancora pronto, dice dove si è fermato."""
        if client is self.pa and not client.pronto and client.is_alive():
            msg = (f"FUNcube: bloccato in \"{client.fase}\". "
                   "Scollega e ricollega il FUNcube, chiudi gli altri programmi SDR e riprova.")
            self.v_pa_info.set(msg)
            self.v_status.set(msg)

    def _offri_librerie_fcd(self):
        """Installa con pip le librerie del FUNcube, nel Python che fa girare il programma."""
        quali = "la libreria sounddevice" if os.name == "nt" else "le librerie hidapi e sounddevice"
        if not messagebox.askyesno("FUNcube", f"Per il FUNcube {'manca' if os.name == 'nt' else 'mancano'} {quali}.\n\n"
                                   "La installo adesso? (serve internet, circa un minuto)"):
            return
        self.v_pa_info.set("Installazione delle librerie del FUNcube in corso...")
        self.v_status.set("Installazione delle librerie del FUNcube in corso...")

        def lavora():
            import sys
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                pacchetti = ["sounddevice"] if os.name == "nt" else ["hidapi", "sounddevice"]
                r = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade",
                                    *pacchetti], capture_output=True, text=True,
                                   timeout=300, creationflags=flags)
                righe = [x for x in (r.stdout + r.stderr).splitlines() if x.strip()]
                ok = r.returncode == 0
                testo = (righe[-1] if ok and righe else "\n".join(righe[-6:])) or "nessun messaggio"
            except (OSError, subprocess.TimeoutExpired) as e:
                ok, testo = False, str(e)
            self.q.put(("sdr_pip", (ok, testo)))
        threading.Thread(target=lavora, daemon=True).start()

    # ---- SDR++
    def _toggle_sdrpp(self):
        if self.sdrpp:
            self.sdrpp.stop()
            self.sdrpp = None
            self.v_status.set("SDR++ scollegato")
            return
        try:
            porta = int(self.v_spp_porta.get())
        except ValueError:
            messagebox.showwarning("SDR++", "Porta di SDR++ non valida (Impostazioni).")
            return
        host = self.v_spp_host.get().strip() or "127.0.0.1"
        if self.rigctl and porta == self.rigctl.porta and host in ("127.0.0.1", "localhost"):
            messagebox.showwarning(
                "SDR++", f"Il PONTE di questo programma sta usando la porta {porta}, la stessa di "
                "SDR++. Per SDR++ il ponte non serve: fermalo (tasto PONTE) e riprova, "
                "oppure cambia una delle due porte in Impostazioni.")
            return
        self.sdrpp = SdrppSync(host, porta, self.q)
        self.sdrpp.start()
        self.v_status.set(f"Collegamento a SDR++ su {host}:{porta}...")

    def _sdrpp_evento(self, tipo, dato):
        if tipo == "sdrpp_chiuso":
            if dato is self.sdrpp:
                self.sdrpp = None
            return
        obj, val = (dato, None) if tipo == "sdrpp_ok" else dato
        if obj is not self.sdrpp:
            return
        if tipo == "sdrpp_ok":
            self.v_status.set("SDR++ collegato: segue la radio; un click in SDR++ sintonizza la radio")
        elif tipo == "sdrpp_avviso":
            self.v_status.set(val)
        elif tipo == "sdrpp_err":
            self.sdrpp = None
            self.v_status.set(f"SDR++: {val}  (in SDR++ il modulo Rigctl Server è avviato con Start?)")
        elif tipo == "sdrpp_freq":
            if self.radio and not self._in_tx() and not self.sweeping:   # anche TX dal microfono
                self._imposta_freq(val)
                self.v_status.set(f"Sintonizzato da SDR++ a {val / 1000:.2f} kHz")

    # ---- ponte rigctl per altri programmi
    def _tab_rigctl(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="SDR++ / rigctl")
        fs = ttk.LabelFrame(tab, text="SDR++: segue la radio, e un click in SDR++ sintonizza la radio")
        fs.pack(fill="x", padx=4, pady=6)
        ttk.Button(fs, text="Collega / scollega SDR++", command=self._toggle_sdrpp).grid(
            row=0, column=0, padx=4, pady=4, sticky="w")
        ttk.Label(fs, justify="left", wraplength=740, text=(
            "1. In SDR++ apri Module Manager e aggiungi il modulo \"rigctl_server\" (se non c'è già).\n"
            "2. Nel pannello \"Rigctl Server\" di SDR++: porta 4532, Controlled VFO \"Radio\", "
            "spunta \"Tuning\", poi premi Start.\n"
            "3. Qui premi SDR++ sotto COLLEGAMENTI. Il PONTE per WSJT-X può restare acceso insieme, "
            "purché usi un'altra porta (es. 4533).\n"
            "Non usare il modulo \"Rigctl Client\" di SDR++: serve solo per SDR collegati "
            "all'uscita IF della radio.")).grid(row=1, column=0, sticky="w", padx=4, pady=(0, 6))
        f = ttk.LabelFrame(tab, text="Ponte rigctl (Hamlib NET) - per WSJT-X, programmi di log...")
        f.pack(fill="x", padx=4, pady=6)
        self.v_rig_ptt = tk.BooleanVar(value=False)
        self.btn_rig = ttk.Button(f, text="Avvia ponte", command=self._rigctl_toggle)
        self.btn_rig.grid(row=0, column=0, padx=4, pady=4)
        self.lbl_rig = ttk.Label(f, text="Spento (la porta si cambia in Impostazioni)")
        self.lbl_rig.grid(row=0, column=1, columnspan=3, padx=8, sticky="w")
        ttk.Checkbutton(f, text="Consenti PTT dai programmi collegati (serve anche il tasto TX EN acceso sul frontale)",
                        variable=self.v_rig_ptt, command=self._rigctl_ptt).grid(
            row=1, column=0, columnspan=4, sticky="w", padx=4, pady=(0, 4))
        self.lbl_rig_log = ttk.Label(f, text="Ultimo comando ricevuto: nessuno")
        self.lbl_rig_log.grid(row=2, column=0, columnspan=4, sticky="w", padx=4, pady=(0, 4))
        fv = ttk.LabelFrame(tab, text="Porta COM virtuale - per i programmi che vogliono una porta COM "
                                      "(es. WRL CAT Control)")
        fv.pack(fill="x", padx=4, pady=6)
        self.btn_vcom = ttk.Button(fv, text="Avvia porta virtuale", command=self._vcom_toggle)
        self.btn_vcom.grid(row=0, column=0, padx=4, pady=4)
        self.lbl_vcom = ttk.Label(fv, text="Spenta", wraplength=620, justify="left")
        self.lbl_vcom.grid(row=0, column=1, padx=8, sticky="w")
        self.v_vcom_pkt = tk.BooleanVar(value=bool(self.imp.get("vcom_pkt", True)))
        ttk.Checkbutton(fv, variable=self.v_vcom_pkt, command=self._vcom_pkt,
                        text="Modi digitali: quando l'altro programma chiede USB, usa PKT-U "
                             "(interfaccia sulla presa PACKET dietro)").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=4, pady=(0, 6))
        ttk.Label(fv, justify="left", wraplength=740, text=(
            "1. Installa com0com (gratuito) e crea una coppia di porte, es. COM20 <-> COM21.\n"
            "2. In Impostazioni > Ponte rigctl > \"COM virtuale\" scrivi la prima (COM20) e salva.\n"
            "3. Qui premi \"Avvia porta virtuale\" (la radio deve essere connessa).\n"
            "4. Nell'altro programma scegli Yaesu FT-2000, la SECONDA porta (COM21), 4800 baud, "
            "2 stop bit.\nPer trasmettere dall'altro programma servono TX EN e \"Consenti PTT\" qui "
            "sopra.")).grid(row=1, column=0, columnspan=3, sticky="w", padx=4, pady=(0, 6))
        istruzioni = (
            "Come si usa:\n"
            "1. Connetti la radio qui e premi PONTE (o \"Avvia ponte\").\n"
            "2. In WSJT-X o nel programma di log scegli come radio "
            "\"Hamlib NET rigctl\", indirizzo 127.0.0.1, porta "
            f"{self.v_rig_porta.get()}. Non va scelta la porta COM: la usa già questo programma.\n"
            "3. Il ponte accetta solo programmi su questo PC.\n\n"
            "Il PTT dai programmi collegati (es. WSJT-X) usa lo stesso PTT di qui: stesso "
            "rilascio automatico e bloccato durante la scansione dello Scope.\n\n"
            "ATTENZIONE: l'SDR deve essere staccato dall'antenna quando trasmetti "
            "(commutatore T/R per SDR), altrimenti la potenza della radio lo danneggia.")
        ttk.Label(tab, text=istruzioni, justify="left", wraplength=760).pack(
            anchor="w", padx=8, pady=6)

    def _vcom_pkt(self):
        self.imp["vcom_pkt"] = bool(self.v_vcom_pkt.get())
        if getattr(self, "vcom", None):
            self.vcom.usb_pkt = self.v_vcom_pkt.get()

    def _vcom_toggle(self):
        if self.vcom:
            self.vcom.stop()
            self.vcom = None
            self.btn_vcom.config(text="Avvia porta virtuale")
            self.lbl_vcom.config(text="Spenta")
            self.v_status.set("Porta COM virtuale fermata")
            return
        porta = self.v_vcom.get().strip()
        if not porta:
            messagebox.showinfo("Porta virtuale", "Scrivi prima la porta in Impostazioni > "
                                "Ponte rigctl > \"COM virtuale\" (es. COM20).")
            self._mostra("impostazioni")
            return
        if porta.upper() == self.v_porta.get().strip().upper():
            messagebox.showwarning("Porta virtuale", "È la porta della radio: scegli una porta "
                                   "della coppia creata con com0com.")
            return
        self.vcom = PortaVirtuale(porta, lambda: self.radio, self._rigctl_stato, self.q)
        self.vcom.usb_pkt = self.v_vcom_pkt.get()
        self.vcom.start()
        self.btn_vcom.config(text="Ferma porta virtuale")
        self.lbl_vcom.config(text=f"Apertura di {porta}...")

    def _vcom_evento(self, tipo, dato):
        if tipo == "vcom_ok" and dato is self.vcom:
            self.lbl_vcom.config(text=f"Attiva su {dato.porta}: l'altro programma usa l'altra porta "
                                      "della coppia")
            self.v_status.set(f"Porta COM virtuale attiva su {dato.porta}")
        elif tipo == "vcom_err" and dato[0] is self.vcom:
            self.vcom = None
            self.btn_vcom.config(text="Avvia porta virtuale")
            self.lbl_vcom.config(text=f"Errore: {dato[1]}")
            self.v_status.set(f"Porta COM virtuale: {dato[1]}  (la coppia com0com esiste? "
                              "è già usata da un altro programma?)")

    def _rigctl_stato(self):
        """Chiamata dal thread del ponte: legge solo valori semplici."""
        return self.hz, self.modo, self.tx, self.radio is not None

    def _rigctl_toggle(self):
        if self.rigctl:
            self.rigctl.stop()
            self.rigctl = None
            self.btn_rig.config(text="Avvia ponte")
            self.lbl_rig.config(text="Spento")
            self.v_status.set("Ponte rigctl fermato")
            return
        try:
            porta = int(self.v_rig_porta.get())
        except ValueError:
            messagebox.showwarning("Ponte", "Porta non valida.")
            return
        self.rigctl = RigctlServer(porta, self._rigctl_stato, self.q)
        self.rigctl.ptt_ok = self.v_rig_ptt.get()
        self.rigctl.start()
        self.btn_rig.config(text="Ferma ponte")
        self.lbl_rig.config(text=f"In ascolto su 127.0.0.1:{porta} - programmi collegati: 0")

    def _rigctl_ptt(self):
        if self.rigctl:
            self.rigctl.ptt_ok = self.v_rig_ptt.get()

    def _rigctl_evento(self, tipo, dato):
        if tipo == "rig_freq" and self.radio and not self.tx:
            self._imposta_freq(dato)
        elif tipo == "rig_mode" and self.radio and not self.tx:
            self.radio.invia(f"MD0{MODI[dato]};")
        elif tipo == "rig_ptt":
            if not dato:
                self._fine_tx()
            elif not self.v_rig_ptt.get():
                self.v_status.set("PTT rifiutato: spunta \"Consenti PTT dai programmi collegati\" (scheda SDR++ / rigctl).")
            elif not (self.v_abilita_tx.get() and self.radio):
                self.v_status.set("PTT richiesto da un programma collegato: premi il tasto TX EN sul frontale (si accende arancione).")
            elif not self.tx:
                self._toggle_tx()
                self.v_status.set("PTT da WSJT-X: radio in trasmissione.")
        elif tipo == "rigctl_log" and dato[0] is self.rigctl:
            self.lbl_rig_log.config(text="Ultimo comando ricevuto: " + dato[1])
        elif tipo == "rigctl_client" and dato[0] is self.rigctl:
            self.lbl_rig.config(text=f"In ascolto su 127.0.0.1:{self.rigctl.porta} - "
                                     f"programmi collegati: {dato[1]}")
        elif tipo == "rigctl_err" and dato[0] is self.rigctl:
            self.rigctl = None
            self.btn_rig.config(text="Avvia ponte")
            self.lbl_rig.config(text="Spento")
            self.v_status.set(f"Ponte rigctl: {dato[1]} (porta già usata da un altro programma?)")

    # ---- comandi CAT
    def _tab_comandi(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Comandi")

        fb = ttk.LabelFrame(tab, text="Banda")
        fb.pack(fill="x", padx=4, pady=3)
        for nome, cod in BS_CODICI.items():
            ttk.Button(fb, text=nome, width=6,
                       command=lambda c=cod: self._cmd(f"BS{c};")).pack(side="left", padx=2, pady=3)

        # due colonne, così il tab entra anche in finestre basse o con lo zoom di Windows
        corpo = ttk.Frame(tab)
        corpo.pack(fill="both", expand=True)
        sx = ttk.Frame(corpo)
        sx.pack(side="left", fill="y", anchor="n")
        dx = ttk.Frame(corpo)
        dx.pack(side="left", fill="both", expand=True, anchor="n")

        # colonna destra: prima i cursori, così sono sempre visibili
        fl = ttk.LabelFrame(dx, text="Livelli (inviati quando rilasci il cursore)")
        fl.pack(fill="x", padx=4, pady=3)
        for r, (et, pref, iniz, lo, hi) in enumerate(LIVELLI):
            var = tk.IntVar(value=iniz)
            ttk.Label(fl, text=et).grid(row=r, column=0, sticky="e", padx=6, pady=2)
            lbl = ttk.Label(fl, text=str(iniz), width=4)
            sc = ttk.Scale(fl, from_=lo, to=hi, length=180, orient="horizontal",
                           command=lambda v, x=var, l=lbl: (x.set(int(float(v))),
                                                            l.config(text=str(x.get()))))
            sc.set(iniz)
            sc.grid(row=r, column=1, padx=4, pady=2)
            lbl.grid(row=r, column=2, sticky="w")
            sc.bind("<ButtonRelease-1>",
                    lambda _e, p=pref, x=var: self._cmd(f"{p}{x.get():03d};"))

        fv = ttk.LabelFrame(dx, text="VFO")
        fv.pack(fill="x", padx=4, pady=3)
        for i, (et, cmd) in enumerate(GRUPPO_VFO):
            ttk.Button(fv, text=et, width=12, command=lambda x=cmd: self._cmd(x)).grid(
                row=i // 2, column=i % 2, padx=2, pady=2)

        # colonna sinistra: modo e ricezione
        fm = ttk.LabelFrame(sx, text="Modo")
        fm.pack(fill="x", padx=4, pady=3)
        for i, (nome, cod) in enumerate(MODI.items()):
            ttk.Button(fm, text=nome, width=7, command=lambda c=cod: self._cmd(f"MD0{c};")).grid(
                row=i // 6, column=i % 6, padx=2, pady=2)

        frx = ttk.LabelFrame(sx, text="Ricezione")
        frx.pack(fill="x", padx=4, pady=3)
        for r, (titolo, voci) in enumerate(GRUPPI_RX):
            ttk.Label(frx, text=titolo).grid(row=r, column=0, sticky="e", padx=6, pady=1)
            for c, (et, cmd) in enumerate(voci, start=1):
                ttk.Button(frx, text=et, width=6,
                           command=lambda x=cmd: self._cmd(x)).grid(row=r, column=c, padx=2, pady=1)

        fman = ttk.LabelFrame(dx, text="Comando manuale (risposta nella barra di stato)")
        fman.pack(fill="x", padx=4, pady=3)
        self.v_man = tk.StringVar()
        e = ttk.Entry(fman, textvariable=self.v_man, width=20)
        e.pack(side="left", padx=4, pady=3)
        e.bind("<Return>", lambda _e: self._cmd_manuale())
        ttk.Button(fman, text="Invia", command=self._cmd_manuale).pack(side="left", padx=4)
        ttk.Label(fman, text="es. FA;  MD0;  TX;").pack(side="left", padx=8)
        ttk.Label(fman, text="Risposta:").pack(side="left", padx=(8, 2))
        ttk.Label(fman, textvariable=self.v_man_risp, foreground="#c00000",
                  font=("Consolas", 10, "bold")).pack(side="left", padx=2)

    def _cmd(self, cmd):
        if not self.radio:
            self.v_status.set("Connetti prima la radio.")
            return
        self.radio.invia(cmd)
        self.v_status.set(f"Inviato: {cmd}")
        self._stato_da_comando(cmd)

    def _stato_da_comando(self, cmd):
        """Aggiorna subito il display con l'effetto del comando, senza aspettare la lettura."""
        m = re.match(r"^(PA0|RA0|GT0|NB0|NR0|NA0|MD1)(\w+);$", cmd)
        if m:
            self.st[m.group(1)] = m.group(2)
        elif re.match(r"^MD0\w;$", cmd):
            self.modo = MODI_INV.get(cmd[3], self.modo)
        elif cmd == "AB;" and self.hz:
            self.st["FB"] = str(self.hz)
        elif cmd == "SV;" and self.hz and self.st.get("FB", "").isdigit():
            self.hz, self.st["FB"] = int(self.st["FB"]), str(self.hz)
        else:
            return
        self._aggiorna_pannello()

    def _cmd_manuale(self):
        if not self.radio:
            self.v_status.set("Connetti prima la radio.")
            return
        cmd = self.v_man.get().strip().upper()
        if not cmd:
            return
        if not cmd.endswith(";"):
            cmd += ";"
        # "TX;", "MX;", "AC;" senza numero sono solo letture: non trasmettono
        if cmd.startswith(CMD_TX) and len(cmd) > 3:
            if not self.v_abilita_tx.get():
                messagebox.showwarning("Comandi", "Comando di trasmissione: "
                                       "premi prima il tasto TX EN sul frontale.")
                return
            # TX passa dal PTT dell'interfaccia, così resta attivo il timeout
            if cmd.startswith("TX"):
                if cmd == "TX0;":
                    self._fine_tx()
                elif not self.tx:
                    self._toggle_tx()
                return
        self.radio.invia_raw(cmd)

    def _wf_disegna_scala(self):
        self.cv_wf.delete("scala")
        fmax = int(self.v_fmax.get())
        passo = 250 if fmax <= 2000 else (500 if fmax <= 4000 else 1000)
        for hz in range(0, fmax + 1, passo):
            x = hz / fmax * (WF_W - 1)
            self.cv_wf.create_line(x, 11, x, WF_SCALA, fill="#bbbbbb", tags="scala")
            self.cv_wf.create_text(min(max(x, 14), WF_W - 14), 0, text=str(hz),
                                   anchor="n", fill="#bbbbbb", tags="scala")

    def _wf_cambia_banda(self, _evt=None):
        if AUDIO_OK:
            self.wf_img[:] = 0
        self.wf_floor = None
        self._wf_disegna_scala()

    def _wf_audio_da_x(self, x):
        return min(max(x, 0), WF_W - 1) / (WF_W - 1) * int(self.v_fmax.get())

    def _wf_click(self, evt):
        af = self._wf_audio_da_x(evt.x)
        testo = f"Audio: {af:.0f} Hz"
        if self.hz and self.modo == "USB":
            testo += f"  ->  {(self.hz + af) / 1000:.3f} kHz"
        elif self.hz and self.modo == "LSB":
            testo += f"  ->  {(self.hz - af) / 1000:.3f} kHz"
        self.v_wf_info.set(testo)

    def _wf_doppio_click(self, evt):
        af = self._wf_audio_da_x(evt.x)
        if not (self.radio and self.hz and self.modo in ("USB", "LSB")):
            self.v_wf_info.set("Per sintonizzare serve la radio connessa in USB o LSB.")
            return
        nuova = self.hz + af - WF_PITCH if self.modo == "USB" else self.hz - af + WF_PITCH
        self.radio.invia(self.radio.fa_cmd(nuova))
        self.v_wf_info.set(f"Sintonizzato a {nuova / 1000:.3f} kHz "
                           f"(segnale portato a {WF_PITCH} Hz)")

    def _wf_callback(self, indata, _frames, _time, _status):
        x = indata[:, 0]
        n = len(self.wf_buf)
        if len(x) >= n:
            self.wf_buf = x[-n:].copy()
        else:
            self.wf_buf = np.concatenate((self.wf_buf[len(x):], x))

    def _wf_toggle(self):
        if self.stream:
            self._wf_stop()
            return
        if not AUDIO_OK:
            messagebox.showinfo("Waterfall", "Installa le librerie:\npip install numpy sounddevice")
            return
        sel = self.v_audio.get()
        if not sel:
            messagebox.showwarning("Waterfall", "Nessun ingresso audio selezionato.")
            return
        try:
            idx = int(sel.split(":")[0])
            sr = int(sd.query_devices(idx)["default_samplerate"])
            n = 2 ** int(round(math.log2(sr / 10)))      # circa 10 Hz per bin
            self.wf_buf = np.zeros(n, np.float32)
            self.wf_win = np.hanning(n)
            self.wf_freq = np.fft.rfftfreq(n, 1 / sr)
            self.stream = sd.InputStream(device=idx, channels=1, samplerate=sr,
                                         dtype="float32", callback=self._wf_callback)
            self.stream.start()
        except Exception as e:
            self.stream = None
            messagebox.showerror("Waterfall", str(e))
            return
        self.wf_floor = None
        self.btn_wf.config(text="Ferma audio")
        if int(self.v_fmax.get()) > sr / 2:
            self.v_wf_info.set(f"Attenzione: la scheda campiona a {sr} Hz, "
                               f"sopra {sr // 2} Hz il waterfall resta vuoto.")
        self._wf_tick()

    def _wf_tick(self):
        if not self.stream:
            return
        fmax = int(self.v_fmax.get())
        row = riga_waterfall(self.wf_buf, self.wf_win, self.wf_freq, fmax, WF_W)
        if self.v_auto.get():
            p = float(np.percentile(row, 30))
            self.wf_floor = p if self.wf_floor is None else 0.95 * self.wf_floor + 0.05 * p
            lo = self.wf_floor
        else:
            lo = self.v_liv.get()
        self.wf_img[1:] = self.wf_img[:-1]
        self.wf_img[0] = colora(row, lo, max(self.v_rng.get(), 1.0))
        ppm = b"P6 %d %d 255\n" % (WF_W, WF_H) + self.wf_img.tobytes()
        self.wf_photo = tk.PhotoImage(data=ppm, format="PPM")
        self.cv_wf.itemconfig(self.wf_item, image=self.wf_photo)
        self.wf_job = self.after(100, self._wf_tick)

    def _wf_stop(self):
        if self.wf_job:
            self.after_cancel(self.wf_job)
            self.wf_job = None
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self.btn_wf.config(text="Avvia audio")

    # ---- radio
    def _toggle_radio(self):
        if self.radio:
            self._fine_tx()
            self._ptt_chiudi()
            self.radio.stop()
            self.radio = None
            self.tx_radio = False
            self._scope_reset()
            self._abilita_tx()
            self.v_status.set("Radio disconnessa")
            return
        try:
            baud = int(self.v_baud.get())
            stop = int(self.v_stop.get())
        except ValueError:
            messagebox.showwarning("Radio", "Baud rate o stop bit non validi.")
            return
        self.radio = RadioWorker(self.v_porta.get(), baud, stop, self.q, self.v_linee.get())
        self.radio.start()
        self._ptt_apri()
        self.v_status.set(f"Connessione alla radio su {self.v_porta.get()}...")
        self._abilita_tx()          # se TX EN era già acceso

    def _abilita_tx(self):
        if not (self.v_abilita_tx.get() and self.radio):
            self._fine_tx()
        self._aggiorna_pannello()

    def _toggle_tx(self):
        if not self.radio:
            return
        if self.tx:
            self._fine_tx()
        elif self.sweeping:
            self.v_status.set("PTT bloccato: scansione dello Scope in corso.")
        else:
            self.radio.invia("TX1;")
            self._ptt_linea(True)
            self.tx = True
            self._aggiorna_pannello()
            self.tx_timer = self.after(TX_TIMEOUT_MS, self._fine_tx)

    def _fine_tx(self):
        if self.tx_timer:
            self.after_cancel(self.tx_timer)
            self.tx_timer = None
        if self.tx and self.radio:
            self.radio.invia("TX0;")
        self._ptt_linea(False)
        self.tx = False
        self._aggiorna_pannello()

    # ---- porta PTT dell'interfaccia (es. MAD su COM10): tenuta a riposo, attiva solo in TX
    def _ptt_apri(self):
        self._ptt_chiudi()
        porta = self.v_ptt_porta.get().strip()
        if not porta:
            return
        try:
            ser = serial.Serial(baudrate=9600, timeout=0)
            ser.dtr, ser.rts = self._ptt_stato(False)    # riposo PRIMA di aprire
            ser.port = porta
            ser.open()
            ser.dtr, ser.rts = self._ptt_stato(False)
            self.ptt_ser = ser
            self.v_status.set(f"Porta PTT {porta} aperta e a riposo ({self.v_ptt_modo.get()})")
        except (serial.SerialException, ValueError) as e:
            self.ptt_ser = None
            self.v_status.set(f"Porta PTT {porta}: {e} (è usata da un altro programma?)")

    def _ptt_stato(self, tx):
        """(dtr, rts) per riposo (tx=False) o trasmissione (tx=True)."""
        modo = self.v_ptt_modo.get()
        attivo = tx != modo.endswith("invertito")
        return (attivo, False) if modo.startswith("DTR") else (False, attivo)

    def _ptt_linea(self, tx):
        ser = getattr(self, "ptt_ser", None)
        if ser:
            try:
                ser.dtr, ser.rts = self._ptt_stato(tx)
            except (serial.SerialException, OSError):
                pass

    def _ptt_chiudi(self):
        ser = getattr(self, "ptt_ser", None)
        self.ptt_ser = None
        if ser:
            try:
                ser.close()
            except (serial.SerialException, OSError):
                pass

    def _imposta_freq(self, hz):
        """Aggiorna subito il display e invia la frequenza alla radio.
        Le richieste ravvicinate (manopola girata in fretta) vengono raggruppate:
        alla radio arriva solo l'ultima, così la coda non si intasa."""
        self.hz = int(round(hz))
        self._tune_t = time.time()
        self._freq_pend = self.hz
        if not self._freq_job:
            self._freq_job = self.after(60, self._invia_freq)
        self._aggiorna_pannello()

    def _invia_freq(self):
        self._freq_job = None
        if self.radio and self._freq_pend:
            self.radio.invia(self.radio.fa_cmd(self._freq_pend))
        self._freq_pend = None

    def _vai_freq(self):
        if not self.radio:
            messagebox.showinfo("Radio", "Connetti prima la radio.")
            return
        try:
            khz = float(self.v_vai.get().strip().replace(",", "."))
        except ValueError:
            messagebox.showwarning("Sintonia", "Frequenza non valida (esempio: 14074 o 7040.5).")
            return
        if not 30 <= khz <= 60000:
            messagebox.showwarning("Sintonia", "Frequenza fuori range (30 - 60000 kHz).")
            return
        self._imposta_freq(khz * 1000)
        self.v_vai.set("")
        self.v_status.set(f"Sintonizzato a {khz:.3f} kHz")

    def _passo(self, direzione):
        if self.lock:
            self.v_status.set("Manopola bloccata: premi LOCK per sbloccarla.")
            return
        if not (self.radio and self.hz):
            return
        nuova = self.hz + direzione * int(self.v_passo.get())
        if 30_000 <= nuova <= 60_000_000:
            self._imposta_freq(nuova)

    def _rotella(self, evt):
        su = evt.num == 4 or getattr(evt, "delta", 0) > 0
        self._kn_ruota(12 if su else -12)     # gira anche la manopola disegnata

    def _aggiorna_radio(self, hz, modo, s):
        if hz is not None:
            self.ultimo_dato = time.time()
            if time.time() - self._tune_t > 0.8:   # non tornare indietro mentre giri la manopola
                self.hz = hz
        if modo:
            self.modo = modo
        self.s_val = s
        self._aggiorna_pannello()

    # ---- cluster
    def _toggle_cluster(self):
        if self.cluster:
            self.cluster.stop()
            self.cluster = None
            self.btn_cl.config(text="Connetti cluster")
            return
        call = self.v_call.get().strip().upper()
        if not call:
            messagebox.showwarning("Cluster", "Inserisci il tuo nominativo in Impostazioni.")
            self._mostra("impostazioni")
            return
        try:
            port = int(self.v_cport.get())
        except ValueError:
            messagebox.showwarning("Cluster", "Porta non valida.")
            return
        self.cluster = ClusterClient(self.v_host.get().strip(), port, call, self.q)
        self.cluster.start()
        self.btn_cl.config(text="Disconnetti cluster")
        self.v_status.set("Connessione al cluster...")

    def _esporta_sdrpp(self):
        """Salva gli spot nel formato 'Import' del Frequency Manager di SDR++."""
        if not self.spots:
            messagebox.showinfo("Spot per SDR++", "Non ci sono spot: collega prima il cluster.",
                                parent=self.fin["cluster"])
            return
        path = filedialog.asksaveasfilename(
            parent=self.fin["cluster"], title="Salva gli spot per SDR++",
            initialfile="spot_cluster.json", defaultextension=".json",
            filetypes=[("JSON (SDR++ Frequency Manager)", "*.json")])
        if not path:
            return
        n = scrivi_spot_sdrpp(path, self.spots)
        self.v_status.set(f"{n} spot salvati in {os.path.basename(path)}: in SDR++ apri Frequency "
                          "Manager > Import")

    def _aggiungi_spot(self, spot):
        self.spots.append(spot)
        del self.spots[:-MAX_SPOT]
        self._mostra_spot(spot)
        self._spot_banda_chiave = None      # la lista accanto allo spettro va rifatta

    # ---- spot del cluster accanto allo spettro
    def _stato_spot(self, dx, khz):
        paese = self.cty.cerca(dx) if self.cty else ""
        return self.log.stato(dx.upper(), banda_di(khz), paese)

    def _spot_eta_max(self):
        v = getattr(self, "v_spot_eta", None)
        return SPOT_ETA.get(v.get(), None) if v else None

    def _spot_recenti(self, filtro=None):
        """{nominativo: spot più recente}, solo gli spot non più vecchi dell'età scelta."""
        eta_max = self._spot_eta_max()
        adesso = datetime.datetime.now(datetime.timezone.utc)
        out = {}
        for sp in self.spots:
            if filtro and not filtro(sp):
                continue
            eta = eta_spot_min(sp[0], adesso)
            if eta_max is not None and eta > eta_max:
                continue
            vecchio = out.get(sp[2])
            if vecchio is None or eta <= eta_spot_min(vecchio[0], adesso):
                out[sp[2]] = sp
        return out

    def _pannello_spot(self, padre, alto):
        fr = ttk.Frame(padre)
        fr.pack(side="left", fill="y", padx=(6, 0))             # lista stretta: più spazio alla mappa
        testa = ttk.Frame(fr)
        testa.pack(fill="x")
        self.v_spot_titolo = tk.StringVar(value="Spot in banda")
        ttk.Label(testa, textvariable=self.v_spot_titolo, font=("TkDefaultFont", 9, "bold")).pack(
            side="left")
        self.btn_cl2 = ttk.Button(testa, text="Connetti", command=self._toggle_cluster)
        self.btn_cl2.pack(side="right")
        self.v_spot_eta = tk.StringVar(value=self.imp.get("spot_eta", "30 min"))
        cb = ttk.Combobox(testa, textvariable=self.v_spot_eta, width=7, state="readonly",
                          values=list(SPOT_ETA))
        cb.pack(side="right", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda _e: self._salva_impostazioni())
        ttk.Label(testa, text="ultimi").pack(side="right")
        cols = ("freq", "dx", "paese")
        righe = max(6, (alto - 50) // 20)
        self.tree_bs = ttk.Treeview(fr, columns=cols, show="headings", height=righe,
                                    style="Cluster.Treeview")
        for c, t, w in zip(cols, ("kHz", "DX", "Paese"), (62, 78, 120)):
            self.tree_bs.heading(c, text=t)
            self.tree_bs.column(c, width=w, anchor="w", stretch=(c == "paese"))
        colora_tag_cluster(self.tree_bs)
        self.tree_bs.tag_configure("in_vista", font=("TkDefaultFont", 9, "bold"))
        self.tree_bs.pack(fill="both", expand=True, pady=(2, 0))
        self.tree_bs.bind("<Double-1>", self._sintonizza_bs)
        piede = ttk.Frame(fr)
        piede.pack(fill="x")
        self.lbl_bs = ttk.Label(piede, text="Doppio click = sintonia",
                                font=("TkDefaultFont", 8))
        self.lbl_bs.pack(side="left")
        self.v_bs_vista = tk.StringVar()
        ttk.Button(piede, textvariable=self.v_bs_vista, width=14,
                   command=self._bs_cambia_vista).pack(side="right")
        # mappa di fianco alla lista degli spot (si può nascondere)
        self.fr_mini = ttk.Frame(padre)
        self.cv_mini = tk.Canvas(self.fr_mini, width=MINI_W, height=MINI_H, bg="#020608",
                                 highlightthickness=1, highlightbackground=TASTO_BORDO)
        self.cv_mini.pack(pady=(22, 0))                 # in linea con la lista degli spot
        self.mappa_mini = MappaMondo(self.cv_mini, MINI_W, MINI_H, etichette=True)
        self._mappa_eventi(self.cv_mini, self.mappa_mini)
        self._spot_banda_chiave = None
        self._bs_mostra_mappa(bool(self.imp.get("mappa_accanto", True)))

    def _aggiorna_spot_banda(self):
        """Lista accanto al panadapter: spot della banda della radio, per frequenza."""
        banda = banda_di(self.hz / 1000) if self.hz else "?"
        vista = self.pa_riga[1:] if getattr(self, "pa_riga", None) else None
        fasce = (round(vista[0] / 5000), round(vista[1] / 5000)) if vista else None
        eta_max = self._spot_eta_max()
        chiave = (banda, len(self.spots), self.spots[-1] if self.spots else None, fasce,
                  self.log.db.total_changes, eta_max, int(time.time() // 60))
        testo = "Disconnetti" if self.cluster else "Connetti"
        if self.btn_cl2.cget("text") != testo:
            self.btn_cl2.config(text=testo)
        if chiave == self._spot_banda_chiave:
            return
        self._spot_banda_chiave = chiave
        tree = self.tree_bs
        tree.delete(*tree.get_children())
        ultimi = self._spot_recenti(lambda sp: banda_di(sp[1]) == banda)
        for _ora, khz, dx, comm, _sp in sorted(ultimi.values(), key=lambda sp: sp[1]):
            paese = self.cty.cerca(dx) if self.cty else ""
            tags = []
            stato = self.log.stato(dx.upper(), banda, paese)
            if stato:
                tags.append(stato)
            if vista and vista[0] <= khz * 1000 <= vista[1]:
                tags.append("in_vista")
            tree.insert("", "end", values=(f"{khz:.1f}", dx, paese or "-"), tags=tags)
        n = len(ultimi)
        self.v_spot_titolo.set(f"Spot in {banda}: {n}" if banda != "?" else "Spot in banda")
        self._spot_eta_ultima = time.time()

    # ---- comandi della radio sotto lo spettro (stessa finestra)
    def _pannello_comandi(self, padre):
        cornice = ttk.LabelFrame(padre, text="Comandi FT-2000D")
        cornice.pack(fill="x", padx=2, pady=(2, 0))
        fr = ttk.Frame(cornice)                 # a sinistra le righe di tasti
        fr.pack(side="left", fill="x")
        self._manopola_piccola(cornice)         # a destra le manopole del VFO-A e del VFO-B
        self._manopola_piccola(cornice, d=88, vfo="B")
        self._pannello_extra(cornice)           # nel mezzo: orologio, antenna/accordatore, log
        r1 = ttk.Frame(fr)
        r1.pack(fill="x", pady=2)
        self.v_cmd_freq = tk.StringVar(value="--.---.---")
        ttk.Button(r1, text="<", width=3, command=lambda: self._passo(-1)).pack(side="left", padx=(4, 0))
        self._vfo_display(r1)
        ttk.Button(r1, text=">", width=3, command=lambda: self._passo(1)).pack(side="left")
        fvfo = ttk.Frame(r1)
        fvfo.pack(side="left", padx=(6, 0))
        for i, (et, cmd) in enumerate((("A > B", "AB;"), ("A / B", "SV;"))):
            ttk.Button(fvfo, text=et, width=6, command=lambda x=cmd: self._cmd(x)).grid(
                row=i, column=0, pady=1)
        ttk.Label(r1, text="Passo").pack(side="left", padx=(8, 2))
        ttk.Combobox(r1, textvariable=self.v_passo, values=PASSI, width=6,
                     state="readonly").pack(side="left")
        self.v_cmd_modo = tk.StringVar(value="---")
        ttk.Label(r1, textvariable=self.v_cmd_modo, width=7,
                  font=("TkDefaultFont", 10, "bold")).pack(side="left", padx=8)
        for nome, cod in BS_CODICI.items():
            ttk.Button(r1, text=nome, width=5,
                       command=lambda c=cod: self._cmd(f"BS{c};")).pack(side="left", padx=1)

        r2 = ttk.Frame(fr)
        r2.pack(fill="x", pady=2)
        for m in ("LSB", "USB", "CW", "AM", "FM", "PKT-U", "RTTY-L", "CW-R"):
            ttk.Button(r2, text=m.replace("-L", ""), width=6,
                       command=lambda c=MODI[m]: self._cmd(f"MD0{c};")).pack(side="left", padx=1)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=6)
        for et, pref, valori in (("ATT", "RA0", ["0", "1", "2", "3"]), ("IPO/AMP", "PA0", ["0", "1", "2"]),
                                 ("NB", "NB0", ["0", "1"]), ("DNR", "NR0", ["0", "1"]),
                                 ("NAR", "NA0", ["0", "1"]), ("AGC", "GT0", ["4", "1", "2", "3"])):
            ttk.Button(r2, text=et, width=8,
                       command=lambda p=pref, v=valori: self._cicla(p, v)).pack(side="left", padx=1)
        ttk.Separator(r2, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Checkbutton(r2, text="TX EN", variable=self.v_abilita_tx,
                        command=self._tx_en_spunta).pack(side="left", padx=2)
        self.btn_cmd_mox = tk.Button(r2, text="MOX", width=6, command=self._mox,
                                     bg=TASTO_FONDO, fg=TASTO_TESTO, activebackground="#c0161b",
                                     activeforeground="#ffffff", relief="flat",
                                     highlightthickness=1, highlightbackground=TASTO_BORDO)
        self.btn_cmd_mox.pack(side="left", padx=2)

        r3 = ttk.Frame(fr)
        r3.pack(fill="x", pady=(2, 4))
        for et, pref, iniz, lo, hi in [("Volume AF", "AG0", 100, 0, 255),
                                       ("Guadagno RF", "RG0", 255, 0, 255),
                                       ("Potenza W", "PC", 50, 10, 200)]:
            var = tk.IntVar(value=iniz)
            ttk.Label(r3, text=et).pack(side="left", padx=(8, 2))
            lbl = ttk.Label(r3, text=str(iniz), width=4)
            sc = ttk.Scale(r3, from_=lo, to=hi, length=150, orient="horizontal",
                           command=lambda v, x=var, l=lbl: (x.set(int(float(v))),
                                                            l.config(text=str(x.get()))))
            sc.set(iniz)
            sc.pack(side="left")
            lbl.pack(side="left")
            sc.bind("<ButtonRelease-1>", lambda _e, p=pref, x=var: self._cmd(f"{p}{x.get():03d};"))
        self.v_cmd_s = tk.StringVar(value="S --")
        self._smeter_piccolo(r3)
        ttk.Label(r3, textvariable=self.v_cmd_s, width=8,
                  font=("TkDefaultFont", 10, "bold")).pack(side="left", padx=4)

    def _tx_en_spunta(self):
        """La spunta ha già cambiato il valore: applica come il tasto TX EN del frontale."""
        self._abilita_tx()
        self.v_status.set("TX abilitato: MOX trasmette (antenna o carico collegati!)"
                          if self.v_abilita_tx.get() else "TX disabilitato")

    def _aggiorna_comandi(self):
        if not getattr(self, "v_cmd_freq", None):
            return
        if self.hz:
            mhz, resto = divmod(int(self.hz), 1_000_000)
            khz, hz = divmod(resto, 1000)
            testo = f"{mhz}.{khz:03d}.{hz:03d}"
        else:
            testo = "--.---.---"
        if self.v_cmd_freq.get() != testo:
            self.v_cmd_freq.set(testo)
        self._vfo_aggiorna()
        modo = self.modo or "---"
        if self.v_cmd_modo.get() != modo:
            self.v_cmd_modo.set(modo)
        if self.s_val is None:
            s_txt = "S --"
        else:
            s_txt = s_testo(s_db(self.s_val))
        if self._in_tx():
            s_txt = "TX"
        if self.v_cmd_s.get() != s_txt:
            self.v_cmd_s.set(s_txt)
        colore, testo_c = ("#c0161b", "#ffffff") if self._in_tx() else (TASTO_FONDO, TASTO_TESTO)
        if self.btn_cmd_mox.cget("bg") != colore:
            self.btn_cmd_mox.config(bg=colore, fg=testo_c)
        self._smeter_aggiorna()
        self._orologio_aggiorna()

    # manopola del VFO (trascina col mouse o usa la rotella; 30 scatti al giro)
    KN2 = 128

    def _manopola_piccola(self, padre, d=None, vfo="A", lato="right"):
        """Manopola del VFO-A (o del VFO-B, più piccola): trascina o rotella, 30 scatti al giro."""
        d = d or self.KN2
        fr = ttk.Frame(padre)
        fr.pack(side=lato, padx=4, pady=2)
        cv = tk.Canvas(fr, width=d, height=d, bg=FR_FONDO, highlightthickness=0, cursor="hand2")
        cv.pack()
        ttk.Label(fr, text=f"VFO-{vfo}", font=("TkDefaultFont", 7, "bold")).pack()
        c = d / 2
        r = d / 2 - (21 if d >= 110 else 16)            # raggio del pomello
        for i in range(60):                             # scala fissa attorno, come sul frontale
            a = math.radians(90 - i * 6)                # 0 in alto, in senso orario
            lungo = i % 6 == 0
            r1, r2 = r + 4, r + (10 if lungo else 7)
            cv.create_line(c + r1 * math.cos(a), c - r1 * math.sin(a),
                           c + r2 * math.cos(a), c - r2 * math.sin(a),
                           fill=TASTO_TESTO if lungo else "#1f7a4a", width=2 if lungo else 1)
        if d >= 110:
            for n in range(10):                         # numeri 0...9 attorno alla scala
                a = math.radians(90 - n * 36)
                rn = r + 16
                cv.create_text(c + rn * math.cos(a), c - rn * math.sin(a), text=str(n),
                               fill=TASTO_TESTO, font=("TkDefaultFont", 7, "bold"))
        cv.create_oval(c - r - 3, c - r - 1, c + r + 3, c + r + 5, fill="#050506", outline="")  # ombra
        for k, col in enumerate(("#1f2226", "#2a2e33", "#33373d", "#3a3f45")):   # gradini del metallo
            rr = r - k * 1.5
            cv.create_oval(c - rr, c - rr, c + rr, c + rr, fill=col, outline="")
        cv.create_arc(c - r + 2, c - r + 2, c + r - 2, c + r - 2, start=95, extent=80,
                      style="arc", outline="#8a9098", width=2)                     # riflesso
        ri = r - 12                                     # disco centrale, un po' più chiaro
        cv.create_oval(c - ri, c - ri, c + ri, c + ri, fill="#2e3237", outline="#1b1d21")
        cv.create_arc(c - ri + 3, c - ri + 3, c + ri - 3, c + ri - 3, start=100, extent=70,
                      style="arc", outline="#5a6068", width=1)
        k = {"cv": cv, "c": c, "r": r, "ang": 90.0, "acc": 0.0, "last": None, "vfo": vfo,
             "zigr": [cv.create_line(0, 0, 0, 0, fill="#5c626a", width=2) for _ in range(48)],
             "foro": cv.create_oval(0, 0, 0, 0, fill="#15171a", outline="#4a5058"),
             "luce": cv.create_oval(0, 0, 0, 0, fill="#6a7078", outline="")}
        self._kn2_disegna(k)
        cv.bind("<ButtonPress-1>", lambda e, k=k: k.update(last=self._kn2_angolo(e, k)))
        cv.bind("<B1-Motion>", lambda e, k=k: self._kn2_trascina(e, k))
        cv.bind("<ButtonRelease-1>", lambda e, k=k: k.update(last=None))
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            cv.bind(ev, lambda e, k=k: self._kn2_rotella(e, k))
        if vfo == "A":
            self.kn2 = k
        else:
            self.kn2b = k
        return k

    def _kn2_disegna(self, k=None):
        k = k or self.kn2
        cv, c, r = k["cv"], k["c"], k["r"]
        for i, it in enumerate(k["zigr"]):              # zigrinatura sul bordo: gira col pomello
            a = math.radians(k["ang"] + i * 7.5)
            co, si = math.cos(a), -math.sin(a)
            cv.coords(it, c + (r - 6) * co, c + (r - 6) * si, c + (r - 1) * co, c + (r - 1) * si)
        a = math.radians(k["ang"])
        rf = max(r - 20, r * 0.55)
        fx, fy = c + rf * math.cos(a), c - rf * math.sin(a)
        dim = 7 if r > 35 else 5
        cv.coords(k["foro"], fx - dim, fy - dim, fx + dim, fy + dim)   # incavo per il dito
        cv.coords(k["luce"], fx - dim + 2, fy - dim + 2, fx - 1, fy - 1)

    def _kn2_angolo(self, e, k=None):
        c = (k or self.kn2)["c"]
        return math.degrees(math.atan2(-(e.y - c), e.x - c))

    def _kn2_ruota(self, gradi, k=None):
        if self.lock:
            self.v_status.set("Manopola bloccata: premi LOCK per sbloccarla.")
            return
        k = k or self.kn2
        k["ang"] -= gradi
        self._kn2_disegna(k)
        k["acc"] += gradi
        scatti = int(k["acc"] / 12)
        if scatti:
            k["acc"] -= scatti * 12
            if k["vfo"] == "A":
                self._passo(scatti)
            else:
                self._passo_b(scatti)

    def _kn2_trascina(self, e, k=None):
        k = k or self.kn2
        if k["last"] is None:
            return
        a = self._kn2_angolo(e, k)
        d = (a - k["last"] + 180) % 360 - 180
        k["last"] = a
        self._kn2_ruota(-d, k)               # senso orario = frequenza su

    def _kn2_rotella(self, evt, k=None):
        su = evt.num == 4 or getattr(evt, "delta", 0) > 0
        self._kn2_ruota(12 if su else -12, k)

    def _passo_b(self, scatti):
        """Sposta il VFO-B del passo scelto (come la manopola del VFO-A)."""
        fb = self._vfo_b_hz()
        if not (self.radio and fb) or self._in_tx():
            return
        nuova = fb + scatti * int(self.v_passo.get())
        if 30_000 <= nuova <= 60_000_000:
            self.radio.invia(self.radio.fa_cmd(nuova).replace("FA", "FB", 1))
            self.st["FB"] = str(nuova)
            self._vfo_aggiorna()

    # ---- orologio, comandi antenna/accordatore/split e log veloce (tra i tasti e le manopole)
    def _pannello_extra(self, padre):
        ex = ttk.Frame(padre)
        ex.pack(side="left", fill="y", padx=(10, 4), pady=2)
        alto = ttk.Frame(ex)
        alto.pack(fill="x")
        # orologio a 7 segmenti: UTC grande, ora locale sotto
        cv = tk.Canvas(alto, width=168, height=58, bg=LCD_FONDO, highlightthickness=1,
                       highlightbackground="#3a3f45")
        cv.pack(side="left")
        cv.create_text(5, 3, text="UTC", anchor="nw", fill=LCD_TESTO, font=("TkDefaultFont", 7, "bold"))
        self.ora_utc = Cifre7(cv, 28, 6, "DD.DD.dd", (14, 26, 3), (8, 15, 2), TASTO_TESTO)
        self.ora_loc = cv.create_text(5, 55, text="", anchor="sw", fill=LCD_TESTO,
                                      font=("TkDefaultFont", 8))
        self._ora_ultima = None
        # antenna, accordatore, split, RIT/XIT
        fa = ttk.Frame(alto)
        fa.pack(side="left", padx=(8, 0))
        tasti = [("ANT 1", lambda: self._cmd("AN01;")), ("ANT 2", lambda: self._cmd("AN02;")),
                 ("TUNER", self._tuner), ("ACCORDA", self._accorda),
                 ("SPLIT", self._split), ("RIT", lambda: self._cicla_semplice("RT")),
                 ("XIT", lambda: self._cicla_semplice("XT")), ("CLAR 0", lambda: self._cmd("RC;"))]
        for i, (et, cmd) in enumerate(tasti):
            ttk.Button(fa, text=et, width=9, command=cmd).grid(row=i // 4, column=i % 4, padx=1, pady=1)
        # log veloce del QSO
        fl = ttk.Frame(ex)
        fl.pack(fill="x", pady=(4, 0))
        self.v_ql_call, self.v_ql_rs, self.v_ql_rr, self.v_ql_nome = (
            tk.StringVar(), tk.StringVar(value="59"), tk.StringVar(value="59"), tk.StringVar())
        self.v_ql_paese = tk.StringVar(value="")
        for et, var, w in (("Nominativo", self.v_ql_call, 11), ("RST dato", self.v_ql_rs, 4),
                           ("ric.", self.v_ql_rr, 4), ("Nome", self.v_ql_nome, 10)):
            ttk.Label(fl, text=et).pack(side="left", padx=(4, 1))
            e = ttk.Entry(fl, textvariable=var, width=w)
            e.pack(side="left")
            e.bind("<Return>", lambda _e: self._ql_salva())
            if var is self.v_ql_call:
                self.ql_entry = e
        ttk.Button(fl, text="Salva QSO", command=self._ql_salva).pack(side="left", padx=6)
        ttk.Label(fl, textvariable=self.v_ql_paese, width=22,
                  font=("TkDefaultFont", 8, "bold")).pack(side="left")
        self.v_ql_call.trace_add("write", lambda *_a: self._ql_paese())

    def _cicla_semplice(self, pref):
        """RIT/XIT: acceso <-> spento, secondo l'ultimo comando inviato."""
        acceso = self.st.get(pref + "_on", False)
        self._cmd(f"{pref}{0 if acceso else 1};")
        self.st[pref + "_on"] = not acceso

    def _split(self):
        acceso = self.st.get("SPLIT_on", False)          # FT3 = trasmette su B, FT2 = su A
        self._cmd("FT2;" if acceso else "FT3;")
        self.st["SPLIT_on"] = not acceso
        self.v_status.set("SPLIT acceso: ricevi su VFO-A, trasmetti su VFO-B" if not acceso
                          else "SPLIT spento")

    def _tuner(self):
        acceso = self.st.get("TUNER_on", False)
        if self._cmd_tx("AC000;" if acceso else "AC001;"):
            self.st["TUNER_on"] = not acceso

    def _accorda(self):
        self._cmd_tx("AC002;")

    def _cmd_tx(self, cmd):
        """Comandi che possono far trasmettere la radio (accordatore): solo con TX EN."""
        if not self.v_abilita_tx.get():
            self.v_status.set("Per l'accordatore premi prima TX EN (accordare vuol dire trasmettere).")
            return False
        self._cmd(cmd)
        return bool(self.radio)

    def _ql_paese(self):
        call = self.v_ql_call.get().strip().upper()
        if not call or not getattr(self, "cty", None) or not getattr(self, "log", None):
            self.v_ql_paese.set("")
            return
        paese = self.cty.cerca(call)
        banda = banda_di(self.hz / 1000) if self.hz else "?"
        stato = self.log.stato(call, banda, paese)
        nota = {"nuovo_paese": "  NUOVO PAESE!", "nuova_banda": "  nuovo in banda",
                "lavorato": "  già lavorato"}.get(stato, "")
        self.v_ql_paese.set((paese or "?") + nota)

    def _ql_salva(self):
        call = self.v_ql_call.get().strip().upper()
        if not call:
            self.v_status.set("Scrivi il nominativo del QSO.")
            return
        if not self.hz:
            self.v_status.set("Frequenza sconosciuta: connetti la radio.")
            return
        self.salva_qso(dict(call=call, khz=self.hz / 1000, mode=self.modo or "USB",
                            rst_s=self.v_ql_rs.get().strip(), rst_r=self.v_ql_rr.get().strip(),
                            nome=self.v_ql_nome.get().strip(), commento=""))
        self.v_ql_call.set("")
        self.v_ql_nome.set("")
        self.ql_entry.focus_set()

    def _orologio_aggiorna(self):
        if not getattr(self, "ora_utc", None):
            return
        adesso = datetime.datetime.now(datetime.timezone.utc)
        chiave = adesso.strftime("%H%M%S")
        if chiave == self._ora_ultima:
            return
        self._ora_ultima = chiave
        self.ora_utc.mostra(chiave)
        locale = adesso.astimezone()
        self.ora_utc.cv.itemconfig(self.ora_loc, text="Locale " + locale.strftime("%H:%M:%S"))

    # display del VFO a 7 segmenti: la rotella sopra una cifra cambia proprio quella cifra
    VFO_PESI = [10_000_000, 1_000_000, 100_000, 10_000, 1_000, 100, 10]

    def _vfo_display(self, padre):
        cv = tk.Canvas(padre, width=262, height=74, bg=LCD_FONDO, highlightthickness=1,
                       highlightbackground="#3a3f45")
        cv.pack(side="left", padx=4)
        cv.create_text(6, 4, text="VFO-A", anchor="nw", fill=LCD_TESTO, font=("TkDefaultFont", 7, "bold"))
        cv.create_line(6, 50, 256, 50, fill="#1c262c")
        cv.create_text(6, 56, text="VFO-B", anchor="nw", fill=LCD_TESTO, font=("TkDefaultFont", 7, "bold"))
        self.vfo_b_modo = cv.create_text(256, 56, text="", anchor="ne", fill=LCD_TESTO,
                                         font=("TkDefaultFont", 7, "bold"))
        self.vfo_b_cifre = Cifre7(cv, 104, 54, "DD.DDD.dd", (9, 16, 2), (6, 11, 2), LCD_TESTO)
        self.vfo_modo = cv.create_text(256, 4, text="", anchor="ne", fill=LCD_TESTO,
                                       font=("TkDefaultFont", 7, "bold"))
        self.vfo_cifre = Cifre7(cv, 46, 8, "DD.DDD.dd", (18, 32, 4), (11, 20, 3), VFO_COLORE)
        self.vfo_segno = cv.create_line(0, 0, 0, 0, fill="#ffb0a8", width=2, state="hidden")
        self.vfo_cv = cv
        cv.bind("<Motion>", self._vfo_mouse)
        cv.bind("<Leave>", lambda _e: cv.itemconfig(self.vfo_segno, state="hidden"))
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            cv.bind(ev, self._vfo_rotella)

    def _vfo_cifra(self, x, y=0):
        """(VFO, indice della cifra) sotto il mouse: VFO 'A' in alto, 'B' sotto."""
        cifre, vfo = (self.vfo_cifre, "A") if y < 50 else (self.vfo_b_cifre, "B")
        for i, (x0, x1) in enumerate(cifre.posizioni):
            if x0 <= x <= x1:
                return vfo, i
        return vfo, None

    def _vfo_mouse(self, evt):
        vfo, i = self._vfo_cifra(evt.x, evt.y)
        if i is None:
            self.vfo_cv.itemconfig(self.vfo_segno, state="hidden")
            return
        cifre = self.vfo_cifre if vfo == "A" else self.vfo_b_cifre
        x0, x1 = cifre.posizioni[i]
        y = 44 if vfo == "A" else 71
        self.vfo_cv.coords(self.vfo_segno, x0 + 3, y, x1 - 3, y)
        self.vfo_cv.itemconfig(self.vfo_segno, state="normal")

    def _vfo_b_hz(self):
        fb = self.st.get("FB", "")
        return int(fb) if fb.isdigit() and int(fb) > 0 else None

    def _vfo_rotella(self, evt):
        vfo, i = self._vfo_cifra(evt.x, getattr(evt, "y", 0))
        if i is None:
            if vfo == "A":
                self._rotella(evt)              # fuori dalle cifre: il passo normale
            return
        if self.lock:
            self.v_status.set("Manopola bloccata: premi LOCK per sbloccarla.")
            return
        su = evt.num == 4 or getattr(evt, "delta", 0) > 0
        delta = (1 if su else -1) * self.VFO_PESI[i]
        if vfo == "A":
            if not (self.radio and self.hz):
                return
            nuova = self.hz + delta
            if 30_000 <= nuova <= 60_000_000:
                self._imposta_freq(nuova)
            return
        fb = self._vfo_b_hz()
        if not (self.radio and fb) or self._in_tx():
            return
        nuova = fb + delta
        if 30_000 <= nuova <= 60_000_000:
            self.radio.invia(self.radio.fa_cmd(nuova).replace("FA", "FB", 1))
            self.st["FB"] = str(nuova)          # subito sul display, la lettura confermerà
            self._vfo_aggiorna()

    def _vfo_aggiorna(self):
        if not getattr(self, "vfo_cifre", None):
            return
        self.vfo_cifre.mostra(cifre_freq(self.hz) if self.hz else None)
        fb = self._vfo_b_hz()
        self.vfo_b_cifre.mostra(cifre_freq(fb) if fb else None)
        modo_b = MODI_INV.get(self.st.get("MD1", "")[:1], "")
        if self.vfo_cv.itemcget(self.vfo_b_modo, "text") != modo_b:
            self.vfo_cv.itemconfig(self.vfo_b_modo, text=modo_b)
        testo = ("TX  " if self._in_tx() else "") + (self.modo or "")
        if self.vfo_cv.itemcget(self.vfo_modo, "text") != testo:
            self.vfo_cv.itemconfig(self.vfo_modo, text=testo,
                                   fill="#ff6a5a" if self._in_tx() else LCD_TESTO)

    # S-meter a barra, con la scala S1...S9 e +20/+40/+60
    SM_W, SM_H = 250, 30

    def _smeter_piccolo(self, padre):
        w, h = self.SM_W, self.SM_H
        cv = tk.Canvas(padre, width=w, height=h, bg=LCD_FONDO, highlightthickness=1,
                       highlightbackground="#3a3f45")
        cv.pack(side="left", padx=(14, 2))
        x = lambda db: 6 + (db - S_MIN) / (S_MAX - S_MIN) * (w - 12)
        for et, db in (("1", -48), ("3", -36), ("5", -24), ("7", -12), ("9", 0),
                       ("+20", 20), ("+40", 40), ("+60", 60)):
            colore = "#ff6a5a" if db > 0 else LCD_TESTO
            cv.create_text(min(x(db), w - 14), 2, text=et, anchor="n", fill=colore,
                           font=("TkDefaultFont", 7))
            cv.create_line(x(db), 13, x(db), 16, fill=colore)
        cv.create_rectangle(x(S_MIN), 18, x(S_MAX), h - 4, outline="#2a3238", fill=LCD_SPENTO)
        self.sm = {"cv": cv, "x": x, "db": S_MIN,
                   "verde": cv.create_rectangle(x(S_MIN), 18, x(S_MIN), h - 4, fill="#3fd17a", outline=""),
                   "rosso": cv.create_rectangle(x(0), 18, x(0), h - 4, fill="#ff4a3a", outline="")}

    def _smeter_aggiorna(self):
        sm = getattr(self, "sm", None)
        if not sm:
            return
        voluto = S_MIN if (self.s_val is None or self._in_tx()) else s_db(self.s_val)
        # sale subito, scende piano (come l'ago di un vero S-meter)
        sm["db"] = voluto if voluto > sm["db"] else sm["db"] + (voluto - sm["db"]) * 0.35
        db, x, cv = sm["db"], sm["x"], sm["cv"]
        h = self.SM_H
        cv.coords(sm["verde"], x(S_MIN), 18, x(min(db, 0)), h - 4)
        cv.coords(sm["rosso"], x(0), 18, x(max(db, 0)), h - 4)

    def _bs_mostra_mappa(self, si):
        """La mappa di fianco agli spot: si mostra o si nasconde (e il programma se lo ricorda)."""
        self.mappa_accanto = si
        if si:
            self.fr_mini.pack(side="left", fill="y", padx=(6, 0), anchor="n")
            self.v_bs_vista.set("Nascondi mappa")
        else:
            self.fr_mini.pack_forget()
            self.v_bs_vista.set("Mostra mappa")

    def _bs_cambia_vista(self):
        self._bs_mostra_mappa(not self.mappa_accanto)
        self._salva_impostazioni()
        if self.mappa_accanto:
            self._mappa_ridisegna(subito=True)
        if "spettro" in self._mostrate:
            self._adatta_finestra("spettro")

    # ---- mappa (scheda grande e piccola accanto allo spettro)
    def _tab_mappa(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text="Mappa")
        alto = ttk.Frame(tab)
        alto.pack(fill="x", pady=(4, 2))
        self.v_mappa_info = tk.StringVar(value="")
        ttk.Label(alto, textvariable=self.v_mappa_info).pack(side="left", padx=4)
        ttk.Button(alto, text="Apri nel browser", command=self._mappa_qso).pack(side="right", padx=4)
        ttk.Label(alto, text="Cerchi: QSO (verde 1-2, arancio 3-9, rosso 10+)   Triangoli: spot "
                  "della banda   Ombra: notte", font=("TkDefaultFont", 8)).pack(side="right", padx=8)
        self.cv_mappa = tk.Canvas(tab, width=MAPPA_W, height=MAPPA_H, bg="#020608",
                                  highlightthickness=0)
        self.cv_mappa.pack(padx=4, pady=2)
        self.mappa_grande = MappaMondo(self.cv_mappa, MAPPA_W, MAPPA_H, etichette=True)
        self._mappa_eventi(self.cv_mappa, self.mappa_grande)
        self._mappa_chiave = None
        self._mappa_t = 0.0
        self._mappa_qso_cache = (None, [])
        self._terre_carica()

    def _mappa_eventi(self, cv, mappa):
        def su(evt):
            righe = []
            sp = mappa.spot_vicino(evt.x, evt.y)       # spot e QSO nello stesso paese: tutti e due
            if sp:
                righe += [f"Spot {sp[2]}   {sp[1]:.1f} kHz   alle {sp[0]}Z",
                          (sp[3].strip() + "   " if sp[3].strip() else "") + "(doppio click = sintonia)"]
            p = mappa.qso_vicino(evt.x, evt.y)
            if p:
                q = p["qso"]
                if righe:
                    righe.append("")
                righe.append(f"QSO {p['nome']}:  {len(q)}")
                righe += [f"{x['call']}   {x['banda']} {x['modo']}   {x['data']}" for x in q[:8]]
                if len(q) > 8:
                    righe.append(f"... e altri {len(q) - 8}")
            mappa.suggerimento(evt.x, evt.y, righe or None)
        cv.bind("<Leave>", lambda _e: mappa.suggerimento(0, 0, None))
        def doppio(evt):
            sp = mappa.spot_vicino(evt.x, evt.y)
            if sp:
                self._sintonizza_spot(sp[1], sp[2], sp[3])
        cv.bind("<Motion>", su)
        cv.bind("<Double-1>", doppio)

    def _terre_carica(self):
        path = os.path.join(QUI, TERRE_FILE)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    self._terre_imposta(leggi_terre(fh.read()))
                return
            except (OSError, ValueError):
                pass

        def lavora():
            try:
                self.q.put(("mappa_terre", leggi_terre(scarica_terre(path))))
            except (OSError, ValueError) as e:
                self.q.put(("status", f"Mappa: {e}"))
        threading.Thread(target=lavora, daemon=True).start()

    def _terre_imposta(self, anelli):
        self.mappa_grande.terre = anelli
        self.mappa_mini.terre = anelli
        self._mappa_ridisegna(subito=True)

    def _mappa_ridisegna(self, subito=False):
        """Ridisegna le mappe visibili quando cambia qualcosa (o almeno una volta al minuto)."""
        if not getattr(self, "mappa_grande", None):
            return
        grande = self.cv_mappa.winfo_viewable()
        mini = self.cv_mini.winfo_ismapped()
        if not (grande or mini or subito):
            return
        banda = banda_di(self.hz / 1000) if self.hz else "?"
        chiave = (banda, len(self.spots), self.spots[-1] if self.spots else None,
                  self.log.db.total_changes, self._spot_eta_max(), self.v_call.get(),
                  len(self.mappa_grande.terre))
        if not subito and chiave == self._mappa_chiave and time.time() - self._mappa_t < 60:
            return
        self._mappa_chiave, self._mappa_t = chiave, time.time()
        if self._mappa_qso_cache[0] != self.log.db.total_changes:      # QSO: solo se cambia il log
            d = dati_mappa(self.log, self.cty, self.v_call.get().strip().upper())
            self._mappa_qso_cache = (self.log.db.total_changes, d)
        d = self._mappa_qso_cache[1]
        spot = []
        if self.cty:
            for sp in self._spot_recenti(lambda x: banda_di(x[1]) == banda).values():
                paese = self.cty.cerca(sp[2])
                pos = self.cty.coord.get(paese)
                if pos:
                    spot.append((sp, self.log.stato(sp[2].upper(), banda, paese), *pos))
        casa = tuple(d["casa"]) if d and d.get("casa") else None
        punti = d["punti"] if d else []
        for m in (self.mappa_grande, self.mappa_mini):
            m.disegna(punti, casa, spot)
        n = sum(len(p["qso"]) for p in punti)
        self.v_mappa_info.set(f"QSO sulla mappa: {n}   Spot in {banda}: {len(spot)}"
                              + ("" if self.cty else "   (manca cty.dat: niente posizioni)"))

    def _sintonizza_bs(self, _evt):
        sel = self.tree_bs.selection()
        if not sel:
            return
        freq, dx, _paese = self.tree_bs.item(sel[0], "values")
        comm = next((sp[3] for sp in reversed(self.spots) if sp[2] == dx), "")
        self._sintonizza_spot(float(freq), dx, comm)

    def _rifiltra(self):
        """Ricostruisce la lista quando cambia il filtro di banda."""
        self.tree.delete(*self.tree.get_children())
        for spot in self.spots:
            self._mostra_spot(spot)

    def _mostra_spot(self, spot):
        ora, freq, dx, comm, spotter = spot
        banda = banda_di(freq)
        filtro = self.v_banda.get()
        if filtro != "Tutte" and banda != filtro:
            return
        paese = self.cty.cerca(dx) if self.cty else ""
        tag = self.log.stato(dx.upper(), banda, paese)
        self.tree.insert("", 0, values=(ora, f"{freq:.1f}", dx, paese or "-", comm, spotter),
                         tags=(tag,) if tag else ())
        for iid in self.tree.get_children()[MAX_SPOT:]:
            self.tree.delete(iid)

    def _ricolora(self):
        for iid in self.tree.get_children():
            ora, freq, dx, paese, *_ = self.tree.item(iid, "values")
            tag = self.log.stato(dx.upper(), banda_di(float(freq)),
                                 "" if paese == "-" else paese)
            self.tree.item(iid, tags=(tag,) if tag else ())

    def _sintonizza(self, _evt):
        sel = self.tree.selection()
        if not sel:
            return
        _ora, freq, dx, _paese, comm, _sp = self.tree.item(sel[0], "values")
        self._sintonizza_spot(float(freq), dx, comm)

    def _sintonizza_spot(self, khz, dx, comm):
        if not self.radio:
            messagebox.showinfo("Radio", "Connetti prima la radio.")
            return
        if self._in_tx():
            self.v_status.set("Non ora: stai trasmettendo.")
            return
        c = comm.upper()
        if "CW" in c:
            modo = "CW"
        elif any(p in c for p in PAROLE_DIGI):
            modo = MODO_DIGI
        else:
            modo = "LSB" if khz < 10000 else "USB"
        self.radio.invia(self.radio.fa_cmd(khz * 1000))
        self.radio.invia(f"MD0{MODI[modo]};")
        self.v_status.set(f"Sintonizzato su {dx}: {khz:.1f} kHz {modo}")

    # ---- log
    def _apri_log_dialog(self):
        call, khz = "", (self.hz / 1000 if self.hz else None)
        # usa lo spot selezionato solo se stai guardando il tab del cluster
        sel = self.tree.selection() if self.fin["cluster"].winfo_viewable() else ()
        if sel:
            vals = self.tree.item(sel[0], "values")
            call = vals[2]
            if khz is None:
                khz = float(vals[1])
        QsoDialog(self, call, khz, self.modo)

    def salva_qso(self, q):
        q["paese"] = self.cty.cerca(q["call"]) if self.cty else ""
        self.log.aggiungi(q)
        self._ricarica_log()
        self._ricolora()
        self.v_status.set(f"QSO salvato: {q['call']} {q['khz']:.1f} kHz {q['mode']}")

    def _ricarica_log(self):
        self.tree_log.delete(*self.tree_log.get_children())
        for ts, call, khz, modo, rs, rr, paese, nome in self.log.ultimi():
            self.tree_log.insert("", "end", values=(
                ts, call, f"{khz:.1f}", modo, f"{rs}/{rr}", paese or "-", nome or ""))
        self._ricarica_paesi()

    def _mappa_qso(self):
        """Scrive la mappa dei QSO (pagina web) e la apre nel browser."""
        dati = dati_mappa(self.log, self.cty, self.v_call.get().strip().upper())
        if not dati["punti"]:
            messagebox.showinfo("Mappa QSO", "Nessun QSO da mettere sulla mappa.\n\n"
                                "Servono QSO nel Log (o importati da ADIF) e il file cty.dat "
                                "per sapere dove sono i paesi.")
            return
        path = os.path.join(QUI, "mappa_qso.html")
        try:
            scrivi_mappa(path, dati)
        except OSError as e:
            messagebox.showerror("Mappa QSO", f"Non riesco a scrivere la mappa:\n{e}")
            return
        import webbrowser
        webbrowser.open("file:///" + path.replace("\\", "/").lstrip("/"))
        n = sum(len(p["qso"]) for p in dati["punti"])
        self.v_status.set(f"Mappa con {n} QSO aperta nel browser ({path})")

    def _importa(self):
        cartella_wsjtx = os.path.join(os.environ.get("LOCALAPPDATA", ""), "WSJT-X")
        path = filedialog.askopenfilename(
            title="File ADIF da importare (WSJT-X: wsjtx_log.adi)",
            initialdir=cartella_wsjtx if os.path.isdir(cartella_wsjtx) else None,
            filetypes=[("ADIF", "*.adi *.adif *.ADI"), ("Tutti i file", "*.*")])
        if not path:
            return
        try:
            nuovi, doppi, scarti = self.log.importa_adif(path, self.cty)
        except OSError as e:
            messagebox.showerror("Importa ADIF", f"Non riesco a leggere il file:\n{e}")
            return
        self._ricarica_log()
        self._ricolora()
        testo = f"Importati {nuovi} QSO"
        if doppi:
            testo += f", {doppi} già presenti (saltati)"
        if scarti:
            testo += f", {scarti} senza nominativo (scartati)"
        if not self.cty:
            testo += ".  ATTENZIONE: manca cty.dat, i paesi non sono stati riconosciuti"
        self.v_status.set(testo)
        messagebox.showinfo("Importa ADIF", testo)

    def _esporta(self):
        path = filedialog.asksaveasfilename(
            defaultextension=".adi", filetypes=[("ADIF", "*.adi *.adif")])
        if path:
            n = self.log.esporta_adif(path)
            self.v_status.set(f"Esportati {n} QSO in {path}")

    # ---- errori imprevisti: scritti in un file e mostrati, invece di bloccare tutto
    ERR_PATH = os.path.join(QUI, "errori_ft2000d.txt")

    def report_callback_exception(self, tipo, valore, tb):
        """Tk chiama questa funzione quando un comando o un timer solleva un errore."""
        import traceback
        testo = "".join(traceback.format_exception(tipo, valore, tb))
        try:
            with open(self.ERR_PATH, "a", encoding="utf-8") as fh:
                fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}  [v55]\n{testo}\n")
        except OSError:
            pass
        try:
            self.v_status.set(f"Errore interno: {tipo.__name__}: {valore}  "
                              f"(dettagli in {os.path.basename(self.ERR_PATH)})")
        except Exception:
            pass

    # ---- coda eventi dai thread
    def _pump(self):
        try:
            self._pump_giro()
        except Exception:
            import sys
            self.report_callback_exception(*sys.exc_info())
        finally:
            self.after(200, self._pump)     # la coda non si deve mai fermare

    def _pump_giro(self):
        try:
            while True:
                tipo, dato = self.q.get_nowait()
                if tipo == "status":
                    self.v_status.set(dato)
                elif tipo == "mappa_terre":
                    self._terre_imposta(dato)
                elif tipo == "risposta":
                    self.v_man_risp.set(dato)
                elif tipo == "spot":
                    self._aggiungi_spot(dato)
                elif tipo == "radio":
                    self._aggiorna_radio(*dato)
                elif tipo == "tx_radio":
                    if dato != self.tx_radio:
                        self.tx_radio = dato
                        self._aggiorna_pannello()
                elif tipo == "stato":
                    self.st[dato[0]] = dato[1]
                    self._aggiorna_pannello()
                elif tipo.startswith("rig"):
                    self._rigctl_evento(tipo, dato)
                elif tipo.startswith("vcom_"):
                    self._vcom_evento(tipo, dato)
                elif tipo.startswith("sdrpp_"):
                    self._sdrpp_evento(tipo, dato)
                elif tipo.startswith("sdr_"):
                    self._pa_evento(tipo, dato)
                elif tipo == "sweep_punto":
                    if self.sweeping:
                        self.scope_corr.append(dato)
                        self.scope_sporco = True
                elif tipo == "sweep_fine":
                    if self.sweeping:
                        self._scope_fine(dato)
                elif tipo == "radio_err":
                    worker, msg = dato
                    if worker is self.radio:
                        self.radio = None
                        self.tx_radio = False
                        self._scope_reset()
                        self._fine_tx()
                        self.v_status.set(f"Errore radio: {msg}")
                elif tipo == "cluster_closed" and dato is self.cluster:
                    self.cluster = None
                    self.btn_cl.config(text="Connetti cluster")
        except queue.Empty:
            pass
        self._aggiorna_spie()
        self._pa_controllo_tx()
        self._aggiorna_spot_banda()
        self._aggiorna_comandi()
        self._mappa_ridisegna()
        if self.vcom and getattr(self.vcom, "ser", None):     # diagnosi della porta virtuale
            v = self.vcom
            if v.n_comandi == 0:
                testo = (f"Attiva su {v.porta}: nessun comando ricevuto finora (l'altro programma "
                         "è collegato all'ALTRA porta della coppia?)")
            else:
                testo = f"Attiva su {v.porta}: {v.n_comandi} comandi.  Ultimi: " + "  ".join(v.ultimi)
            if self.lbl_vcom.cget("text") != testo:
                self.lbl_vcom.config(text=testo)
        if self.sdrpp and self.hz and self.radio:   # la radio comanda: SDR++ la segue
            self.sdrpp.target = (self.hz, self.modo)
        if self.scope_sporco:           # ridisegna una volta per giro, non a ogni punto
            self.scope_sporco = False
            self._scope_disegna()

    def _scope_reset(self):
        self.sweeping = False
        self.btn_scope.config(text="Avvia scansione")

    def _chiudi(self):
        self._salva_impostazioni()
        self._wf_stop()
        self._fine_tx()
        if self.radio:
            self.radio.stop()        # TX0; è in coda prima dello stop
            self.radio.join(timeout=2)   # aspetta che sia davvero inviato
        if self.cluster:
            self.cluster.stop()
        if self.rigctl:
            self.rigctl.stop()
        if self.pa:
            self.pa.stop()
        if self.rtl_proc:
            self.rtl_proc.ferma()
        if self.sdrpp:
            self.sdrpp.stop()
        if self.vcom:
            self.vcom.stop()
        self.destroy()


if __name__ == "__main__":
    try:
        App().mainloop()
    except Exception:
        import traceback
        traceback.print_exc()
        input("\nErrore. Premi Invio per chiudere...")
