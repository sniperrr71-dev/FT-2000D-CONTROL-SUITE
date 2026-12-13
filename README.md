# FT-2000D Control

Programma in Python per controllare lo **Yaesu FT-2000 / FT-2000D** dal PC, con spettro SDR, DX cluster, mappa e log QSO in un'unica finestra.

Funziona su **Windows** e su **Linux** (provato su Ubuntu e Linux Mint).

## Funzioni

- **CAT**: frequenza, modo, S-meter, VFO-A e VFO-B, bande, ATT/IPO/NB/DNR/AGC, antenna, accordatore, split, RIT/XIT
- **Frontale** con manopole VFO-A e VFO-B, orologio UTC/locale e log veloce del QSO
- **Spettro e waterfall** da SDR:
  - RTL-SDR (V3, V4) tramite `rtl_tcp`
  - FUNcube Dongle Pro / Pro+ (diretto, senza librerie esterne su Linux)
- **DX cluster** con spot colorati (nuovo paese, nuova banda, già lavorato) e spot sullo spettro
- **Mappa** degli spot e dei QSO, con terminatore giorno/notte e griglia Maidenhead
- **Log QSO** (SQLite) con import/export ADIF
- **Ponte rigctl** (Hamlib NET, 127.0.0.1:4533) per WSJT-X, SDR++ e programmi di log
- **Porta COM virtuale** per programmi che vogliono una porta seriale (es. World Radio League)
- Sicurezza in trasmissione: **TX EN** obbligatorio, PTT esterno da consentire a mano, MOX con spegnimento automatico dopo 60 s

## Installazione

### Linux (Mint / Ubuntu)

1. Scarica `ft2000d_gui.py` e `installa_ft2000d.sh` nella stessa cartella.
2. Facoltativo: aggiungi `cty.dat` (o lo zip **Big CTY** da [country-files.com](https://www.country-files.com)).
3. Nel Terminale, dentro quella cartella:
   ```
   bash installa_ft2000d.sh
   ```
4. Riavvia il PC e apri **FT-2000D** dal menu.
5. In **Impostazioni → Radio (CAT)**: porta `/dev/ttyUSB0`, 4800 baud, 2 stop bit.

### Windows

1. Installa **Python 3.12 o 3.13** da [python.org](https://www.python.org) spuntando *Add python.exe to PATH*.
2. Nel Prompt dei comandi:
   ```
   py -m pip install -r requirements.txt
   ```
3. Avvia `ft2000d_gui.py` con doppio clic.
4. In **Impostazioni → Radio (CAT)**: la porta COM del cavo CAT, 4800 baud, 2 stop bit.

Oppure scarica il file **.exe** dalla pagina *Releases*, se disponibile.

## Uso rapido

1. Accendi la radio, apri il programma, premi **Connetti**.
2. Avvia lo **spettro** (rtl_tcp o FUNcube) e il **cluster**.
3. Doppio clic su uno spot o sulla mappa per sintonizzare la radio.
4. Per trasmettere dal programma serve **TX EN** acceso.

### FT8 con WSJT-X

- Nel programma: **Connetti**, **TX EN**, scheda *SDR++ / rigctl* → **Avvia ponte** e spunta **Consenti PTT dai programmi collegati**.
- WSJT-X → Radio: **Hamlib NET rigctl**, `127.0.0.1:4533`, PTT = **CAT**, Mode = **Data/Pkt**.
- Radio in **PKT-U** con l'interfaccia audio sulla presa **PACKET**.

## Note per Linux

- Il FUNcube e le interfacce audio USB possono essere occupati da PipeWire: in `pavucontrol` → *Configurazione* mettili su **Spento**.
- RTL-SDR: se compare `usb_open error -3`, aggiungi la regola udev per `0bda:2838` (vedi `installa_ft2000d.sh`).

## File creati dal programma

Nella stessa cartella del programma vengono creati il log (`qsolog.db`), le impostazioni (`.json`) e il file delle terre per la mappa. Non vanno caricati su GitHub: sono già esclusi da `.gitignore`.

## Avvertenze

- Comandi CAT verificati su FT-2000D. Alcuni comandi (antenna, accordatore, split, RIT/XIT) vanno verificati sulla propria radio.
- Se usi un SDR sulla stessa antenna del trasmettitore, proteggilo con uno switch TX/RX e/o un limitatore RF.
- Il programma è fornito così com'è, senza garanzia (vedi `LICENSE`).

## Librerie usate

| Libreria | Uso | Licenza |
| --- | --- | --- |
| [Python](https://www.python.org) e Tkinter | Linguaggio e interfaccia grafica | PSF License |
| [pyserial](https://github.com/pyserial/pyserial) | Porta seriale (CAT) | BSD 3-Clause |
| [NumPy](https://numpy.org) | Calcolo dello spettro | BSD 3-Clause |
| [sounddevice](https://github.com/spatialaudio/python-sounddevice) | Audio del FUNcube su Windows | MIT |
| [PortAudio](http://www.portaudio.com) (tramite sounddevice) | Audio | MIT |
| [PyInstaller](https://pyinstaller.org) (solo per creare l'.exe) | Pacchetto per Windows | GPL con eccezione per i programmi creati |

Dati scaricati o letti dalla cartella dell'utente, non inclusi in questo progetto:

- `cty.dat` / Big CTY – [country-files.com](https://www.country-files.com) (AD1C)
- Contorni delle terre per la mappa – [Natural Earth](https://www.naturalearthdata.com), di pubblico dominio

## Marchi

Progetto indipendente, **non affiliato né approvato da Yaesu Musen Co., Ltd.**
"Yaesu" e "FT-2000" sono marchi dei rispettivi proprietari e sono usati solo per indicare con quale radio funziona il programma.
Allo stesso modo il programma non è affiliato con FUNcube, RTL-SDR Blog, WSJT-X, SDR++ o World Radio League.

## Licenza

IU6EVN MARCO
