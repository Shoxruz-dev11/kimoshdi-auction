# Jonli Kimoshdi

FastAPI, PostgreSQL, Redis va oddiy HTML/JavaScript asosidagi virtual tanga auksion MVP.

## Ishga tushirish

Docker bilan:

```powershell
Copy-Item .env.example .env
docker compose up --build
```

Ilova `http://localhost:8000` manzilida ochiladi. Lokal sinov uchun Python 3.12+:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:DATABASE_URL = "sqlite:///./auction.db"
alembic upgrade head
uvicorn app.main:app --reload
```

API hujjatlari `/docs` manzilida. Hisob yaratganda 1 000 000 butun tanga beriladi. Lotga boshlanish/tugash vaqti, boshlang‘ich narx va minimal qadam kiriting; rasm `image_url` sifatida beriladi.
Kirish oynasida ro‘yxatdan o‘tishda foydalanuvchi nomi va Gmail manzili belgilanadi; tizimga ikkala usuldan istalgani bilan kirish mumkin.
Kirish holati brauzerda saqlanadi, server vaqtincha uzilganda sessiya o‘chirilmaydi. JWT muddati standart holatda 30 kun (`ACCESS_TOKEN_MINUTES=43200`); akkauntdan faqat yuqoridagi profil menyusidagi “Chiqish” tugmasi bilan chiqiladi.

## Ishlash prinsiplari

- Taklif va eskrou yangilanishi bitta DB tranzaksiyasida; PostgreSQL’da lot qatori `SELECT ... FOR UPDATE` bilan qulflanadi. SQLite testlarda yozuv tranzaksiyasi `BEGIN IMMEDIATE` bilan ketma-ketlashtiriladi.
- Yetakchining taklifi vaqtincha balansdan yechiladi, oshirib yuborilganda qaytariladi. Savdo yopilganda escrow sotuvchiga beriladi; yashirin minimal narx bajarilmasa escrow egasiga qaytadi.
- Har bir balans o‘zgarishi `ledger_entries` jadvalida butun son bilan qayd etiladi. Takliflar idempotency kalitini qabul qiladi.
- APScheduler boshlanish va tugash vaqtlarini kuzatadi; Redis pub/sub bir nechta app worker orasida WebSocket yangilanishlarini tarqatadi. Redis sozlanmagan lokal ishga tushirishda WebSocket faqat shu jarayon ichida tarqaladi.
- Avto takliflar faol limitlar ichida narxni keyingi zarur qadamgacha oshiradi. Yakuniga 30 soniyadan kam qolganda qabul qilingan taklif savdoni yana 30 soniyaga uzaytiradi.

## Tekshiruv va yuklama

```powershell
pytest -q
```

Yuklama ssenariysi `AUCTION_ID` berilganda shu lotga ro‘yxatdan o‘tgan virtual foydalanuvchilar bilan taklif yuboradi:

```powershell
pip install -r requirements-loadtest.txt
$env:AUCTION_ID = "1"
locust -f locustfile.py --host http://localhost:8000 -u 200 -r 20 --run-time 2m --headless
```

Yuklama sinovi o‘z foydalanuvchilarini yaratadi; sinovdan keyin ularni bazadan boshqarish mumkin. JWT uchun `JWT_SECRET` qiymatini deploy oldidan kuchli tasodifiy qiymatga almashtiring.
