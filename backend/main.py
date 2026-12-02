# main.py - сервер FastAPI. Он же запускает бота. Именно этот файл запускает Render.

import asyncio
import datetime
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException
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
    user["name"] = name
    return user


class Day(BaseModel):
    date: str
    platform: str


class SaveRequest(BaseModel):
    days: list[Day]


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/availability")
async def my_availability(user=Depends(current_user)):
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    rows = db.get_availability(date_from=yesterday, employee_id=user["id"])
    return [{"date": r["date"], "platform": r["platform"], "is_assigned": bool(r["is_assigned"])} for r in rows]


@app.post("/api/availability")
async def save_availability(req: SaveRequest, user=Depends(current_user)):
    yesterday = datetime.date.today() - datetime.timedelta(days=1)
    if len(req.days) > 62:
        raise HTTPException(400, "Слишком много дней")
    clean = []
    for d in req.days:
        try:
            day = datetime.date.fromisoformat(d.date)
        except ValueError:
            raise HTTPException(400, "Неверная дата")
        if day < yesterday:
            raise HTTPException(400, "Нельзя выбрать прошедший день")
        if d.platform not in db.PLATFORMS:
            raise HTTPException(400, "Неверная площадка")
        clean.append({"date": day.isoformat(), "platform": d.platform})
    db.replace_availability(user["id"], clean, yesterday.isoformat())
    if user["id"] != BOSS_ID:
        await notify_boss(f"📅 {user['name']} обновил(а) доступность: {len(clean)} дн.")
    return {"saved": len(clean)}


# ================= API для кабинетов (сотрудник / начальник) =================
db.init_extra()
REQ_TYPES = ("Обмен", "Выходной", "На выход")


def boss_only(user=Depends(current_user)):
    if user["id"] != BOSS_ID:
        raise HTTPException(403, "Только для начальника")
    return user


async def tell(uid, text):
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass


@app.get("/api/me")
async def me(user=Depends(current_user)):
    return {"id": user["id"], "name": user["name"], "photo": user.get("photo_url"),
            "role": "boss" if user["id"] == BOSS_ID else "employee"}


@app.get("/api/schedule")
async def schedule(date_from: str, date_to: str, user=Depends(current_user)):
    return db.get_availability(date_from, date_to, None if user["id"] == BOSS_ID else user["id"])


class AssignReq(BaseModel):
    employee_id: int
    date: str
    assigned: bool


@app.post("/api/assign")
async def assign(r: AssignReq, user=Depends(boss_only)):
    db.set_assigned(r.employee_id, r.date, r.assigned)
    await tell(r.employee_id, ("✅ Вас поставили в график: " if r.assigned else "❌ Смена снята: ") + r.date)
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


class ReqIn(BaseModel):
    type: str
    date: str
    comment: str = ""


class ReqStatus(BaseModel):
    status: str


@app.get("/api/requests")
async def requests_list(user=Depends(current_user)):
    return db.get_requests(None if user["id"] == BOSS_ID else user["id"])


@app.post("/api/requests")
async def new_request(r: ReqIn, user=Depends(current_user)):
    if r.type not in REQ_TYPES:
        raise HTTPException(400, "Неверный тип")
    try:
        datetime.date.fromisoformat(r.date)
    except ValueError:
        raise HTTPException(400, "Укажите дату")
    db.add_request(user["id"], r.type, r.date, r.comment[:300])
    await notify_boss(f"📝 Новая заявка от {user['name']}: {r.type}, {r.date}")
    return {"ok": True}


@app.post("/api/requests/{rid}")
async def decide(rid: int, s: ReqStatus, user=Depends(boss_only)):
    if s.status not in ("approved", "rejected"):
        raise HTTPException(400, "Неверный статус")
    req = db.set_request_status(rid, s.status)
    if req:
        await tell(req["employee_id"], f"Заявка «{req['type']}» на {req['date']}: " +
                   ("✅ одобрена" if s.status == "approved" else "❌ отклонена"))
    return {"ok": True}
