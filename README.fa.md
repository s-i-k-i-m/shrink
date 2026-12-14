[English](README.md) · [فارسی](README.fa.md)

# 📦 Shrink (فرمت اختصاصی `.shrink` + وب‌اپ و CLI)

یک فرمت کانتینر و فشرده‌ساز اختصاصی (`SHRINK\x01\x00` + مانیفست JSON + جریان XZ) همراه با راستی‌آزمایی فایل‌ها، رابط وب محلی (`app.py`) و ابزار خط فرمان (`shrink_cli.py`).

## اجرا

```bash
pip install -r requirements.txt
python app.py          # یا اجرای run.bat در ویندوز
```

### دستورات خط فرمان

```bash
python shrink_cli.py pack <path> [out.shrink]
python shrink_cli.py unpack <file.shrink> [folder]
python shrink_cli.py info <file.shrink>
```
