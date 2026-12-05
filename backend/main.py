# main.py - сервер FastAPI. Он же запускает бота. Именно этот файл запускает Render.

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from aiogram.types import MenuButtonWebApp, WebAppInfo

import database as db
from bot import bot, dp, BOT_TOKEN, BOSS_ID, WEBAPP_URL, notify_boss


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    # кнопка "График" рядом со строкой ввода у всех пользователей
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="График", web_app=WebAppInfo(url=WEBAPP_URL)))
    task = asyncio.create_task(dp.start_polling(bot, handle_signals=False, close_bot_session=False))
    yield
    task.cancel()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)

# Разрешаем запросы со страницы на GitHub Pages. Защита - проверка initData ниже.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def check_init_data(init_data: str):
    """Проверяет, что данные действительно пришли из Telegram (подпись HMAC).
    Возвращает словарь пользователя или None."""
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash")
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        if time.time() - int(parsed["auth_date"]) > 86400:  # старше суток - не принимаем
            return None
        return json.loads(parsed["user"])
    except Exception:
        return None


def current_user(x_init_data: str = Header(default="")):
    user = check_init_data(x_init_data)
    if not user:
        raise HTTPException(401, "Откройте приложение через Telegram")
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or str(user["id"])
    role = "boss" if user["id"] == BOSS_ID else "employee"
    db.add_employee(user["id"], name, role)
    db.set_photo(user["id"], user.get("photo_url"))
    if user["id"] == BOSS_ID and user.get("username"):
        globals()["BOSS_USERNAME"] = user["username"]   # запоминаем, чтобы дать сотрудникам ссылку на личку
    user["name"] = name
    return user


@app.get("/health")
async def health():
    return {"ok": True}


# ================= API для кабинетов (сотрудник / начальник) =================
db.init_extra()
REQ_TYPES = ("Обмен", "Выходной", "На выход")


def boss_only(user=Depends(current_user)):
    if user["id"] != BOSS_ID:
        raise HTTPException(403, "Только для начальника")
    return user


async def tell(uid, text):
    """Уведомление: сохраняем в приложении (Профиль -> Уведомления) и шлём в чат Telegram."""
    db.add_notification(uid, text)
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass


async def notify_boss(text):
    await tell(BOSS_ID, text)


@app.get("/api/me")
async def me(user=Depends(current_user)):
    return {"id": user["id"], "name": user["name"], "photo": (db.get_employee(user["id"]) or {}).get("photo") or user.get("photo_url"),
            "support": f"https://t.me/{BOSS_USERNAME}" if BOSS_USERNAME else f"tg://user?id={BOSS_ID}",
            "role": "boss" if user["id"] == BOSS_ID else "employee",
            "points": [{"platform": p, "address": a} for p, a in db.POINTS]}


@app.get("/api/schedule")
async def schedule(date_from: str, date_to: str, user=Depends(current_user)):
    return db.get_availability(date_from, date_to, None if user["id"] == BOSS_ID else user["id"])


class AssignReq(BaseModel):
    employee_id: int
    date: str
    platform: str
    assigned: bool


@app.post("/api/assign")
async def assign(r: AssignReq, user=Depends(boss_only)):
    try:
        removed = db.set_assigned(r.employee_id, r.date, r.assigned, r.platform)
    except ValueError as e:
        raise HTTPException(400, str(e))
    for uid, plat, addr in removed:
        await tell(uid, f"ℹ️ Пункт {plat} · {addr} на {r.date} занят другим сотрудником, ваша заявка на него снята.")
    await tell(r.employee_id, ("✅ Вас поставили в график: " if r.assigned else "❌ Смена снята: ") + f"{r.date} ({r.platform})")
    return {"ok": True}


@app.get("/api/staff")
async def staff(user=Depends(boss_only)):
    return [e for e in db.get_all_employees() if e["role"] != "boss"]


class AdjReq(BaseModel):
    employee_id: int
    type: str
    amount: float
    comment: str = ""


@app.get("/api/adjustments")
async def adjustments(user=Depends(current_user)):
    return db.get_all_adjustments() if user["id"] == BOSS_ID else db.get_adjustments(user["id"])


@app.post("/api/adjustments")
async def new_adjustment(r: AdjReq, user=Depends(boss_only)):
    if r.type not in db.ADJUSTMENT_TYPES or r.amount <= 0 or not db.get_employee(r.employee_id):
        raise HTTPException(400, "Проверьте данные")
    db.add_adjustment(r.employee_id, r.type, r.amount, r.comment)
    title = "➖ Вам выписан штраф" if r.type == "fine" else "➕ Вам начислен бонус"
    await tell(r.employee_id, f"{title}: {r.amount:g} ₽\n{r.comment}")
    return {"ok": True}


PAY_PER_HOUR = 250   # руб за полный час работы (по факту: от "пришёл" до "ушёл")
MSK = datetime.timezone(datetime.timedelta(hours=3))   # время для отметок "пришёл/ушёл" - московское


def worked_hours(s):
    """Целые часы работы, считаются только внутри смены: пришёл раньше начала - считаем с начала,
    ушёл позже конца - до конца. Меньше часа - 0 (не засчитывается)."""
    try:
        a = datetime.datetime.fromisoformat(s["checkin"])
        b = datetime.datetime.fromisoformat(s["checkout"])
        day = datetime.datetime.fromisoformat(s["date"]).replace(tzinfo=MSK)
    except (TypeError, ValueError):
        return 0
    start = day + datetime.timedelta(hours=s["start_h"])
    end = day + datetime.timedelta(hours=s["end_h"])
    a, b = max(a, start), min(b, end)
    return max(0, int((b - a).total_seconds() // 3600))


def pay_stats(shifts):
    """Часы и деньги по одобренным сменам: 250 руб за каждый полный отработанный час."""
    hours = sum(worked_hours(s) for s in shifts)
    return hours, hours * PAY_PER_HOUR


class Pt(BaseModel):
    platform: str
    address: str


class DaysReq(BaseModel):
    dates: list[str]
    points: list[Pt]
    start_h: int = 9
    end_h: int = 21
    off: bool = False


@app.post("/api/days")
async def days_save(r: DaysReq, user=Depends(current_user)):
    yesterday = datetime.date.today() - datetime.timedelta(days=1)
    if not r.dates or len(r.dates) > 62 or not (0 <= r.start_h < r.end_h <= 24):
        raise HTTPException(400, "Проверьте дни и часы")
    if any((p.platform, p.address) not in db.POINTS for p in r.points):
        raise HTTPException(400, "Неверный пункт выдачи")
    dates = []
    for d in r.dates:
        try:
            day = datetime.date.fromisoformat(d)
        except ValueError:
            raise HTTPException(400, "Неверная дата")
        if day < yesterday:
            raise HTTPException(400, "Нельзя выбрать прошедший день")
        dates.append(day.isoformat())
    if not r.off and not r.points:
        raise HTTPException(400, "Выберите хотя бы один пункт")
    skipped = db.save_days(user["id"], dates, [p.model_dump() for p in r.points], r.start_h, r.end_h, r.off)
    if user["id"] != BOSS_ID:
        await notify_boss(f"📅 {user['name']} отметил(а) {'выходной' if r.off else 'выходы'}: {len(dates)} дн.")
    return {"ok": True, "skipped": skipped}


@app.get("/api/profile")
async def profile(emp_id: int = 0, user=Depends(current_user)):
    emp_id = emp_id or user["id"]
    if emp_id != user["id"] and user["id"] != BOSS_ID:
        raise HTTPException(403, "Нет доступа")
    e = db.get_employee(emp_id)
    if not e:
        raise HTTPException(404, "Сотрудник не найден")
    shifts = db.get_shifts(emp_id)                       # для календаря: все смены в графике
    hours, earned = pay_stats([s for s in shifts if s["review"] == "approved"])   # деньги - только одобренные
    adj = db.get_adjustments(emp_id)
    return {"id": emp_id, "name": e["name"], "photo": e.get("photo"), "shifts": shifts,
            "hours": hours, "earned": earned,
            "pending": sum(1 for s in shifts if s["review"] == "pending"),
            "bonus": sum(a["amount"] for a in adj if a["type"] == "bonus"),
            "fine": sum(a["amount"] for a in adj if a["type"] == "fine"),
            "fine_count": sum(1 for a in adj if a["type"] == "fine"),
            "personal": db.get_personal(emp_id)}


# ---------- Смена: пришёл / ушёл / проверка ----------
class RowId(BaseModel):
    id: int


class Review(BaseModel):
    id: int
    ok: bool


def my_shift(rid, user):
    row = db.get_row(rid)
    if not row or row["employee_id"] != user["id"] or not row["is_assigned"]:
        raise HTTPException(400, "Смена не найдена")
    return row


@app.post("/api/checkin")
async def checkin(r: RowId, user=Depends(current_user)):
    row = my_shift(r.id, user)
    if row["date"] != datetime.datetime.now(MSK).date().isoformat():
        raise HTTPException(400, "Отметиться можно только в день смены")
    if row["checkin"]:
        raise HTTPException(400, "Вы уже отметились")
    db.set_checkin(r.id, datetime.datetime.now(datetime.timezone.utc).isoformat())
    return {"ok": True}


@app.post("/api/checkout")
async def checkout(r: RowId, user=Depends(current_user)):
    row = my_shift(r.id, user)
    if not row["checkin"] or row["checkout"]:
        raise HTTPException(400, "Сначала отметьте приход")
    db.set_checkout(r.id, datetime.datetime.now(datetime.timezone.utc).isoformat())
    await notify_boss(f"🕓 {user['name']} закончил(а) смену {row['date']} ({row['platform']}). Проверьте в кабинете.")
    return {"ok": True}


@app.get("/api/reviews")
async def reviews(user=Depends(boss_only)):
    return db.get_reviews()


@app.post("/api/review")
async def review(r: Review, user=Depends(boss_only)):
    row = db.get_row(r.id)
    if not row or row["review"] != "pending":
        raise HTTPException(400, "Смена не на проверке")
    db.set_review(r.id, "approved" if r.ok else "rejected")
    await tell(row["employee_id"], f"Смена {row['date']} ({row['platform']}): " + ("✅ одобрена, оплата учтена." if r.ok else "❌ отклонена."))
    return {"ok": True}


# ---------- Реквизиты (видны только самому сотруднику и начальнику) ----------
class Req(BaseModel):
    inn: str = ""
    snils: str = ""
    passport: str = ""
    card: str = ""


@app.get("/api/requisites")
async def requisites_get(emp_id: int = 0, user=Depends(current_user)):
    emp_id = emp_id or user["id"]
    if emp_id != user["id"] and user["id"] != BOSS_ID:
        raise HTTPException(403, "Нет доступа")
    return db.get_requisites(emp_id)


@app.post("/api/requisites")
async def requisites_save(r: Req, user=Depends(current_user)):
    db.save_requisites(user["id"], r.inn.strip()[:50], r.snils.strip()[:50], r.passport.strip()[:200], r.card.strip()[:200])
    return {"ok": True}


# ---------- Заявки на обмен ----------
class NewSwap(BaseModel):
    date: str
    platform: str
    comment: str = ""


class Offer(BaseModel):
    partner_id: int


class Answer(BaseModel):
    ok: bool


@app.get("/api/requests")
async def requests_list(user=Depends(current_user)):
    return db.get_requests(None if user["id"] == BOSS_ID else user["id"])


@app.post("/api/requests")
async def new_request(r: NewSwap, user=Depends(current_user)):
    mine = [x for x in db.get_availability(r.date, r.date, user["id"])
            if x["platform"] == r.platform and x["is_assigned"]]
    if not mine:
        raise HTTPException(400, "У вас нет такой смены в графике")
    db.add_request(user["id"], r.date, r.platform, r.comment[:300])
    await notify_boss(f"🔄 {user['name']} просит обмен смены {r.date} ({r.platform}). Выберите замену в кабинете → Заявки.")
    return {"ok": True}


@app.post("/api/requests/{rid}/offer")
async def offer(rid: int, o: Offer, user=Depends(boss_only)):
    req = db.get_request(rid)
    if not req or req["status"] != "pending" or o.partner_id == req["employee_id"] or not db.get_employee(o.partner_id):
        raise HTTPException(400, "Нельзя предложить этого сотрудника")
    db.update_request(rid, "waiting", o.partner_id)
    await tell(o.partner_id, f"🔄 Вам предлагают взять смену {req['date']} ({req['platform']}). "
                             "Откройте кабинет → Заявки и подтвердите, сможете ли.")
    return {"ok": True}


@app.post("/api/requests/{rid}/reject")
async def reject(rid: int, user=Depends(boss_only)):
    req = db.get_request(rid)
    if req:
        db.update_request(rid, "rejected", None)
        await tell(req["employee_id"], f"❌ Обмен смены {req['date']} отклонён.")
    return {"ok": True}


@app.post("/api/requests/{rid}/answer")
async def answer(rid: int, a: Answer, user=Depends(current_user)):
    req = db.get_request(rid)
    if not req or req["status"] != "waiting" or req["partner_id"] != user["id"]:
        raise HTTPException(400, "Заявка недоступна")
    if a.ok:
        db.do_swap(req["employee_id"], user["id"], req["date"], req["platform"])
        db.update_request(rid, "approved", user["id"])
        await tell(req["employee_id"], f"✅ Обмен смены {req['date']} состоялся: вас заменит {user['name']}.")
        await notify_boss(f"✅ {user['name']} взял(а) смену {req['date']} ({req['platform']}).")
    else:
        db.update_request(rid, "pending", None)
        await notify_boss(f"⚠️ {user['name']} не может взять смену {req['date']}. Выберите другого сотрудника.")
    return {"ok": True}


# ================= Выходные, занятые ПВЗ, отклонение заявок =================
BOSS_USERNAME = ""


@app.get("/api/dayoffs")
async def dayoffs(date_from: str, date_to: str, user=Depends(current_user)):
    return db.get_dayoffs(date_from, date_to, None if user["id"] == BOSS_ID else user["id"])


@app.get("/api/taken")
async def taken(date_from: str, date_to: str, user=Depends(current_user)):
    return db.get_taken(date_from, date_to)


@app.post("/api/availability/reject")
async def reject_row(r: RowId, user=Depends(boss_only)):
    row = db.get_row(r.id)
    if not row or row["is_assigned"]:
        raise HTTPException(400, "Заявка не найдена")
    db.delete_row(r.id)
    await tell(row["employee_id"], f"❌ Ваша заявка на выход {row['date']} ({row['platform']} · {row['address']}) отклонена.")
    return {"ok": True}


# ================= Уведомления в приложении =================
@app.get("/api/notifications")
async def notifications(user=Depends(current_user)):
    items, unread = db.get_notifications(user["id"])
    return {"items": items, "unread": unread}


@app.post("/api/notifications/read")
async def notifications_read(user=Depends(current_user)):
    db.mark_notifications_read(user["id"])
    return {"ok": True}


# ================= Личные данные и аватарка =================
class Personal(BaseModel):
    first_name: str = ""
    last_name: str = ""
    age: str = ""


class Ava(BaseModel):
    data: str | None = None


@app.get("/api/personal")
async def personal_get(emp_id: int = 0, user=Depends(current_user)):
    emp_id = emp_id or user["id"]
    if emp_id != user["id"] and user["id"] != BOSS_ID:
        raise HTTPException(403, "Нет доступа")
    return db.get_personal(emp_id)


@app.post("/api/personal")
async def personal_save(p: Personal, user=Depends(current_user)):
    age = p.age.strip()
    if age and (not age.isdigit() or not 5 <= int(age) <= 100):
        raise HTTPException(400, "Возраст указан неверно")
    db.save_personal(user["id"], p.first_name.strip()[:40], p.last_name.strip()[:40], age)
    return {"ok": True}


@app.post("/api/avatar")
async def avatar_set(a: Ava, user=Depends(current_user)):
    if a.data is None:
        db.reset_avatar(user["id"], user.get("photo_url"))
    else:
        if not a.data.startswith("data:image/") or "," not in a.data or len(a.data) > 250_000:
            raise HTTPException(400, "Неверная картинка")
        db.set_avatar(user["id"], a.data, int(time.time()))
    return {"ok": True}


@app.get("/api/avatar/{uid}")
async def avatar_get(uid: int):
    data = db.get_avatar(uid)
    if not data:
        raise HTTPException(404, "Нет аватарки")
    return Response(content=base64.b64decode(data.split(",", 1)[1]), media_type="image/jpeg")
