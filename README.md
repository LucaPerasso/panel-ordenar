# ORDENAR Panel

A small web panel, written in Python, to view and manage an "inbox" folder on a Linux server.
It started from a written spec with the rules, reviewed before any code was written,
and it was built in stages: each stage passed its automated test suite before moving on.

## What it does

- Shows the files in the inbox and the log of the last ORDENAR run.
- Download, upload and move files between folders.
- Never deletes or overwrites: if a name already exists, it saves as `name_A`, `name_B`...
- Optional public mode (`--publico NAME`): anyone on the internet can view and download;
  uploading and moving require the password.

## How it's built

- Python 3.12 standard library only. Nothing to install.
- Listens on 127.0.0.1 only. To reach it from another computer, use an SSH tunnel or a Cloudflare tunnel.
- The password is random on every start and is never saved to any file.
- Checks the Host and Origin of every request and limits upload size.

## Files

- `panel.py`: the web panel.
- `registrar.py`: runs `~/practica/ordenar.py` and saves a log of each run, which the panel shows.

`ordenar.py` lives in its own repository: [ORDENAR](https://github.com/LucaPerasso/ordenar).

## Usage

```
python3 panel.py --puerto 8765 --bandeja ~/practica/bandeja
```

The console prints the link with the password to open in the browser.
The interface and messages are in Spanish.

## Stages

1. View the inbox · 2. Download · 3. Upload · 4. Move · 5. Internet access with its own domain.
