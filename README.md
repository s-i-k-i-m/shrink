[English](README.md) · [فارسی](README.fa.md)

# 📦 Shrink (`.shrink` Container & Web/CLI Compressor)

A custom archive container format (`SHRINK\x01\x00` magic header + UTF-8 JSON manifest + XZ stream) with integrity verification, a zero-framework local web UI (`app.py`), and a CLI (`shrink_cli.py`).

## Quick Start

```bash
pip install -r requirements.txt
python app.py          # or run.bat on Windows
```

### CLI Usage

```bash
python shrink_cli.py pack <path> [out.shrink]
python shrink_cli.py unpack <file.shrink> [folder]
python shrink_cli.py info <file.shrink>
```
