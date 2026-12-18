from typing import Optional, List, Any
from pathlib import Path
from collections import defaultdict
import logging
from fastapi.templating import Jinja2Templates
from fastapi import UploadFile, File, Body, Query, FastAPI, Request, Depends, HTTPException, Form, Response
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from urllib.parse import quote
import shutil
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, Mapped, mapped_column, DeclarativeBase
import dotenv
from sqlalchemy import text, Integer, DateTime, ForeignKey, CheckConstraint, String
import re
from datetime import datetime, date
import asyncio
import json
from fastapi.encoders import jsonable_encoder
from PIL import Image
import io
import os
import base64
from pydantic import BaseModel

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("lions_vote_manager")

dotenv.load_dotenv()
DATABASE_URL = os.getenv("dburl")
SESSION_SECRET_KEY = os.getenv("SESSION_SECRET_KEY", "supersecretkey")

def get_candi_no() -> int:
    try:
        val = os.getenv("candiNo")
        return int(val) if val is not None else 0
    except (ValueError, TypeError):
        return 0

def get_mode() -> int:
    try:
        val = os.getenv("mode")
        return int(val) if val is not None else 0
    except (ValueError, TypeError):
        return 0

candiNo = get_candi_no()
mode = get_mode()

# Fix SQLAlchemy asyncmy pool_pre_ping missing argument bug for older SQLAlchemy versions
try:
    from sqlalchemy.dialects.mysql.asyncmy import AsyncAdapt_asyncmy_connection
    import inspect
    sig = inspect.signature(AsyncAdapt_asyncmy_connection.ping)
    param = sig.parameters.get("reconnect")
    # Only patch if 'reconnect' parameter exists and has no default value (legacy SQLAlchemy)
    if param is not None and param.default is inspect.Parameter.empty:
        _orig_ping = AsyncAdapt_asyncmy_connection.ping
        def _safe_ping(self, reconnect: bool = False):
            return _orig_ping(self, False)
        AsyncAdapt_asyncmy_connection.ping = _safe_ping
except Exception:
    pass

if DATABASE_URL:
    engine = create_async_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_timeout=10,
        pool_recycle=1800
    )
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
else:
    engine = None
    async_session = None
    logger.warning("환경 변수 'dburl'이 설정되지 않았습니다. .env 파일을 구성하세요.")

app = FastAPI(title="Lions Vote Manager", version="1.0.0")

app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET_KEY)

ALLOWED_ORIGINS_RAW = os.getenv("ALLOWED_ORIGINS", "*")
if ALLOWED_ORIGINS_RAW.strip() == "*":
    ALLOWED_ORIGINS = ["*"]
else:
    ALLOWED_ORIGINS = [o.strip() for o in ALLOWED_ORIGINS_RAW.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
class CompatibleJinja2Templates(Jinja2Templates):
    """
    Starlette 0.x / 1.x 하위 호환성을 제공하는 Jinja2Templates 래퍼.
    구버전 형식: TemplateResponse("name.html", {"request": request, ...})
    신버전 형식: TemplateResponse(request, "name.html", {...})
    키워드 인자 형식: TemplateResponse(name="name.html", context={...})
    모든 호출 패턴을 투명하게 지원합니다.
    """
    def TemplateResponse(self, *args: Any, **kwargs: Any):
        if args and isinstance(args[0], str):
            name = args[0]
            context = args[1] if len(args) > 1 else kwargs.get("context", {})
            status_code = args[2] if len(args) > 2 else kwargs.get("status_code", 200)
            headers = args[3] if len(args) > 3 else kwargs.get("headers")
            media_type = args[4] if len(args) > 4 else kwargs.get("media_type")
            background = args[5] if len(args) > 5 else kwargs.get("background")
            req = kwargs.get("request")
            if req is None and isinstance(context, dict):
                req = context.get("request")
            return super().TemplateResponse(
                request=req,
                name=name,
                context=context,
                status_code=status_code,
                headers=headers,
                media_type=media_type,
                background=background,
            )
        elif "name" in kwargs and "request" not in kwargs:
            context = kwargs.get("context", {})
            req = context.get("request") if isinstance(context, dict) else None
            kwargs["request"] = req
            return super().TemplateResponse(**kwargs)
        return super().TemplateResponse(*args, **kwargs)

templates = CompatibleJinja2Templates(
    directory="templates",
    context_processors=[lambda request: {"session": getattr(request, "session", {})},],
)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/thumbnails", StaticFiles(directory="static/img/members/"), name="thumbnails")
MEMBERPHOTO_DIR = "./static/img/members"
BASE_DIR = Path(__file__).resolve().parent
PHOTO_DIR = Path("./static/img/event_photos")
GSTB_DIR = Path("./static/img/gstbook")
ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class MemoRequest(BaseModel):
    reservNo: int
    image: str


class SseHub:
    def __init__(self):
        self.queues: set[asyncio.Queue] = set()
    def connect(self) -> asyncio.Queue:
        q = asyncio.Queue()
        self.queues.add(q)
        return q
    def disconnect(self, q: asyncio.Queue):
        self.queues.discard(q)
    async def broadcast(self, event: str, data: dict):
        msg = {"event": event, "data": data}
        for q in list(self.queues):
            await q.put(msg)
hub = SseHub()


class Base(DeclarativeBase):
    pass

class RegReservIn(BaseModel):
    dateno: str
    visitTime: str
    visitorCount: int
    memberNos: List[int]
    reservMemo: str | None = None

class RegReservOut(BaseModel):
    reservNo: int

class VoteReserv(Base):
    __tablename__ = "voteReserv"
    reservNo: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    clubNo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    circleNo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reservFrom: Mapped["datetime"] = mapped_column(DateTime, nullable=False)  # DateTime
    visitorCount: Mapped[int] = mapped_column(Integer, nullable=False)
    reservMemo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    __table_args__ = (
        CheckConstraint(
            "(clubNo IS NULL) <> (circleNo IS NULL)",
            name="ck_voteReserv_exactly_one_of_clubNo_circleNo",
        ),
    )


class VisitMembers(Base):
    __tablename__ = "visitMembers"
    visitNo: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reservNo: Mapped[int] = mapped_column(ForeignKey("voteReserv.reservNo"), nullable=False)
    memberNo: Mapped[int] = mapped_column(Integer, nullable=False)


async def resize_image_if_needed(contents: bytes, max_bytes: int = 314572) -> bytes:
    if len(contents) <= max_bytes:
        return contents
    image = Image.open(io.BytesIO(contents))
    img_format = image.format if image.format else 'JPEG'
    quality = 85  # JPEG의 경우
    resample_filter = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS', Image.LANCZOS)
    for trial in range(10):
        buffer = io.BytesIO()
        save_kwargs = {'format': img_format}
        if img_format.upper() in ['JPEG', 'JPG']:
            save_kwargs['quality'] = quality
            save_kwargs['optimize'] = True
        image.save(buffer, **save_kwargs)
        data = buffer.getvalue()
        if len(data) <= max_bytes:
            return data
        if img_format.upper() in ['JPEG', 'JPG'] and quality > 30:
            quality -= 10
        else:
            w, h = image.size
            image = image.resize((int(w * 0.9), int(h * 0.9)), resample_filter)
    return data


async def save_memberPhoto(image_data: bytes, memberno: int, size=(200, 300)):
    os.makedirs(MEMBERPHOTO_DIR, exist_ok=True)
    image = Image.open(io.BytesIO(image_data))
    image.thumbnail(size)
    thumbnail_path = os.path.join(MEMBERPHOTO_DIR, f"mphoto_{memberno}.png")
    image.save(thumbnail_path, format="PNG")
    return thumbnail_path


def dateno_time_to_datetime(dateno: str, visit_time: str) -> datetime:
    if not dateno or len(dateno) < 4:
        raise ValueError("invalid dateno")
    mm = int(dateno[0:2])
    dd = int(dateno[2:4])
    hh, mi = visit_time.split(":")
    hh = int(hh); mi = int(mi)
    y = date.today().year
    return datetime(y, mm, dd, hh, mi, 0)


def next_negative_index(event_no: int, directory: Path) -> int:
    pattern = re.compile(rf"^{re.escape(str(event_no))}-(\-?\d+)\..+$")
    indices = []
    for p in directory.iterdir():
        if not p.is_file():
            continue
        m = pattern.match(p.name)
        if m:
            try:
                indices.append(int(m.group(1)))
            except ValueError:
                pass
    if not indices:
        return -1
    return min(indices)


async def get_db():
    if async_session is None:
        raise HTTPException(status_code=500, detail="Database is not configured. Please set 'dburl' in .env.")
    async with async_session() as session:
        yield session


async def get_reservations(candino: int, db: AsyncSession):
    try:
        query = text("select * from voteReserv where attrib not like :attpatt and candino = :candino order by reservFrom")
        result = await db.execute(query, {"attpatt": "%XXX%", "candino": candino})
        reserv_list = result.fetchall()
        return reserv_list
    except Exception as e:
        logger.error(f"Database query failed(RESERV_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(RESERV_LIST)")


async def get_events(candino: int, db: AsyncSession):
    try:
        query = text("select * from voteEvent where attrib not like :attpatt and candino = :candino order by eventFrom")
        result = await db.execute(query, {"attpatt": "%XXX%", "candino": candino})
        reserv_list = result.fetchall()
        return reserv_list
    except Exception as e:
        logger.error(f"Database query failed(Event_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(Event_LIST)")


async def get_apireserv(db: AsyncSession):
    try:
        query = text("select a.*, b.circleName, c.clubName from voteReserv a left join lionsCircle b on a.circleNo = b.circleNo left join lionsaddr.lionsClub c on a.clubNo = c.clubNo where a.attrib not like :attpatt order by a.reservFrom")
        result = await db.execute(query, {"attpatt": "%XXX%"})
        reserv_list = result.fetchall()
        return reserv_list
    except Exception as e:
        logger.error(f"Database query failed(RESERV_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(RESERV_LIST)")


async def get_club_reserv(clubno: int, db: AsyncSession):
    try:
        query = text("SELECT * FROM voteReserv where attrib not like :attpatt and clubNo = :clubno")
        result = await db.execute(query, {"attpatt": "%XXX%", "clubno": clubno})
        reserv_list = result.fetchall()
        return reserv_list
    except Exception as e:
        logger.error(f"Database query failed(RESERV_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(RESERV_LIST)")


async def get_circle_reserv(circleno: int, db: AsyncSession):
    try:
        query = text("""
            SELECT reservNo, reservFrom, visitorCount
            FROM voteReserv
            WHERE attrib NOT LIKE :attpatt
              AND circleNo = :circleno
            ORDER BY reservFrom DESC
        """)
        result = await db.execute(query, {"attpatt": "%XXX%", "circleno": circleno})
        return result.mappings().all()
    except Exception as e:
        logger.error(f"Database query failed(CIRCLE_RESERV): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(RESERV_LIST)")


async def get_reserv_dtl(reservno: int, db: AsyncSession):
    query = text("""select a.reservNo, a.reservFrom, a.visitorCount, b.circleName, c.clubName, a.reservMemo, a.clubNo, a.circleNo, a.attrib from voteReserv a left join lionsCircle b on a.circleNo = b.circleNo left join lionsClub c on a.clubNo = c.clubNo where reservNo = :reservno""")
    result = await db.execute(query, {"reservno": reservno})
    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"예약 번호 {reservno}를 찾을 수 없습니다.")
    result_dict = {
        "reservNo": row[0],
        "reservFrom": row[1],
        "visitCnt": row[2],
        "reservMemo": row[5],
        "visitorName": (row[3] or row[4]),
        "clubNo": row[6],
        "circleNo": row[7],
        "attrib": row[8]
    }
    return result_dict


async def get_club_dtl(clubno: int, db: AsyncSession):
    query = text("""select 
    a.clubNo,
    a.clubName,
    a.estDate,
    a.regionNo,
    x.infoContent
from lionsClub a
left join (
    select 
        clubNo,
        group_concat(
            concat(
                case infoType
                    when 'SLGAN' then '슬로건: '
                    when 'STF01' then '회장: '
                    when 'STF02' then '총무: '
                    when 'STF03' then '재무: '
                    when 'ESTMB' then '창립회장: '
                    when 'ESTMC' then '창립회원수: '
                    when 'MBCNT' then '현재 회원수: '
                    when 'AINFO' then '봉사실적: '
                    else concat(infoType, ': ')
                end,
                infoContent
            )
            order by field(infoType, 'SLGAN', 'STF01', 'STF02', 'STF03', 'ESTMB', 'ESTMC', 'MBCNT', 'AINFO')
            separator '\n'
        ) as infoContent
    from voteClubaddinfo
    where (attrib = :attr or attrib not like :attpatt)
      and infoContent is not null
      and trim(infoContent) <> ''
    group by clubNo
) x
    on a.clubNo = x.clubNo
where a.clubNo = :clubno""")
    result = await db.execute(query, {"clubno": clubno, "attr": "1000010000", "attpatt": "%XXX%"})
    row = result.fetchone()
    if not row:
        return {"clubNo": clubno, "clubName": "", "estDate": "", "regionNo": "", "memberCount": 0, "infoContent": ""}
    query2 = text("""select count(*) from lionsMember where clubNo = :clubno""")
    result2 = await db.execute(query2, {"clubno": clubno})
    row2 = result2.fetchone()
    member_cnt = row2[0] if row2 else 0
    return {
        "clubNo": row[0],
        "clubName": row[1],
        "estDate": row[2],
        "regionNo": row[3],
        "memberCount": member_cnt,
        "infoContent": row[4] or ""
    }


async def get_visitors(reservno: int, db: AsyncSession):
    query = text("""select a.memberNo,b.memberName,d.clubName, c.rankTitlekor, e.rightNo, a.visitMemo from visitMembers a left join lionsMember b on a.memberNo = b.memberNo left join lionsRank c on c.rankNo = b.rankNo left join lionsClub d on d.clubNo = b.clubNo 
                    left join voteRight e on a.memberNo = e.memberNo where a.reservNo = :reservno""")
    result = await db.execute(query, {"reservno": reservno})
    visitors = result.fetchall()
    return visitors


async def get_clubmembers(clubno:int,db: AsyncSession):
    try:
        query = text("SELECT a.memberNo, a.memberName, a.rankNo, b.rankTitlekor, a.clubNo FROM lionsMember a left join lionsRank b on a.rankNo = b.rankNo where a.clubNo = :clubno")
        result = await db.execute(query, {"clubno": clubno})
        member_list = result.fetchall()
        return member_list
    except Exception as e:
        logger.error(f"Database query failed(CLUBMEMBER_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(CLUBMEMBER_LIST)")


async def get_memberdtl(memberno:int,db: AsyncSession):
    try:
        query = text("SELECT a.memberNo, a.memberName, a.rankNo, a.clubNo FROM lionsMember a where a.memberNo = :memberno")
        result = await db.execute(query, {"memberno": memberno})
        member_dtl = result.fetchone()
        return member_dtl
    except Exception as e:
        logger.error(f"Database query failed(MEMBER_DETAIL): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(MEMBER_DETAIL)")


async def get_clubdtl(clubno:int,db: AsyncSession):
    try:
        query = text("SELECT * FROM lionsClub where clubNo = :clubno")
        result = await db.execute(query, {"clubno": clubno})
        clubdtl = result.fetchone()
        return clubdtl
    except Exception as e:
        logger.error(f"Database query failed(CLUB_DETAIL): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(CLUB_DETAIL)")


async def get_allmembers(db: AsyncSession):
    try:
        query = text("SELECT a.memberNo, a.memberName, a.rankNo, a.clubNo, b.rankTitlekor, c.clubName FROM lionsMember a left join lionsRank b on a.rankNo = b.rankNo  left join lionsClub c on a.clubNo = c.clubNo where a.clubNo != :cno order by c.clubNo")
        result = await db.execute(query,{"cno": 0})
        member_list = result.fetchall()
        return member_list
    except Exception as e:
        logger.error(f"Database query failed(ALLMEMBER_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(ALLMEMBER_LIST)")


async def get_distmembers(db: AsyncSession):
    try:
        query = text("SELECT a.memberNo, a.memberName, a.rankNo, a.clubNo, b.rankTitlekor, c.clubName FROM lionsMember a "
                     "left join lionsRank b on a.rankNo = b.rankNo  left join lionsClub c on a.clubNo = c.clubNo "
                     "where a.clubNo != :cno and a.rankNo not in (19,29,48)order by c.clubNo")
        result = await db.execute(query,{"cno": 0})
        member_list = result.fetchall()
        return member_list
    except Exception as e:
        logger.error(f"Database query failed(DISTMEMBER_LIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(ALLMEMBER_LIST)")


async def get_clublist(db: AsyncSession):
    try:
        query = text("select a.*, b.infoNo from lionsClub a left join voteClubaddinfo b on a.clubNo = b.clubNo and b.infoType='AINFO' where a.attrib not like :attpatt")
        result = await db.execute(query, {"attpatt": "%XXX%"})
        club_list = result.fetchall()
        return club_list
    except Exception as e:
        logger.error(f"Database query failed(CLUBLIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(CLUBLIST)")


async def get_ranklist(db: AsyncSession):
    try:
        query = text("SELECT * FROM lionsRank WHERE attrib = :attpatt AND rankDiv IN ('DIST', 'CLUB') ORDER BY orderNo DESC")
        result = await db.execute(query, {"attpatt": "1000010000"})
        rank_list = result.fetchall()
        return rank_list
    except Exception as e:
        logger.error(f"Database query failed(RANKLIST): {e}")
        raise HTTPException(status_code=500, detail="Database query failed(RANKLIST)")



async def get_circlelist(db: AsyncSession):
    try:
        query = text("select * from lionsCircle where attrib = :attpatt and circleType=:ctype")
        result = await db.execute(query, {"attpatt": "1000010000", "ctype": "VOTEC"})
        circle_list = result.fetchall()
        return circle_list
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="Database query failed(CIRCLELIST)")


async def get_contactlist(db: AsyncSession):
    try:
        query = text("select * from voteContact where attrib = :attpatt")
        result = await db.execute(query, {"attpatt": "1000010000"})
        contact_list = result.fetchall()
        return contact_list
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="Database query failed(CONTACTLIST)")


async def get_notelist(candtype: str, db: AsyncSession):
    try:
        query = text("select * from voteNote where attrib = :attpatt and noteType = :ntype")
        result = await db.execute(query, {"attpatt": "1000010000", "ntype": candtype})
        rows = result.mappings().all()
        note_list = []
        for row in rows:
            row_dict = dict(row)
            for key, value in row_dict.items():
                if isinstance(value, datetime):
                    row_dict[key] = value.strftime('%Y-%m-%d %H:%M:%S')
            note_list.append(row_dict)

        return note_list
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="Database query failed(NOTELIST)")


async def get_contactdtl(contactno:int,db: AsyncSession):
    try:
        query = text("select * from voteContact where contactNo = :contn")
        result = await db.execute(query, {"contn": contactno})
        contact_dtl = result.fetchone()
        return contact_dtl
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="Database query failed(CONTACTDETAIL)")


async def get_notedtl(noteno:int,db: AsyncSession):
    try:
        query = text("select * from voteNote where noteNo = :noten")
        result = await db.execute(query, {"noten": noteno})
        note_dtl = result.fetchone()
        return note_dtl
    except Exception as e:
        print(e)
        raise HTTPException(status_code=500, detail="Database query failed(NOTEDETAIL)")


@app.get("/sse/schedule")
async def sse_schedule(request: Request):
    q = hub.connect()
    async def gen():
        try:
            yield "event: connected\ndata: {}\n\n"

            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    payload = json.dumps(jsonable_encoder(msg["data"]), ensure_ascii=False)
                    yield f"event: {msg['event']}\n"
                    yield f"data: {payload}\n\n"

                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            hub.disconnect(q)
    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@app.get("/favicon.ico")
async def favicon():
    return {"detail": "Favicon is served at /static/favicon.ico"}


@app.api_route("/", response_class=HTMLResponse, methods=["GET", "POST"])
async def login_form(request: Request):
    if get_mode() == 1:
        return RedirectResponse(url="/new_page", status_code=303)
    else:
        if not request.session.get("vote_user_No"):
            return RedirectResponse(url="/noname", status_code=303)
        else:
            return RedirectResponse(url="/success", status_code=303)

@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request, next: str = Query(default="/success")):
    if get_mode() == 1:
        return RedirectResponse(url="/new_page", status_code=303)

    return templates.TemplateResponse("login/login.html", {"request": request, "next": next})


@app.api_route("/done_reserv/{reservno}", methods=["POST"])
async def donereserv(request: Request, reservno: int, db: AsyncSession = Depends(get_db)):
    query = text(
        "UPDATE voteReserv set attrib = :upd , modDate = :now where reservNo = :reservno "
    )
    await db.execute(query, {"upd": "1DONE1DONE", "now": datetime.now(), "reservno": reservno})
    await db.commit()
    reserv_dict = {"reservNo": reservno, "reservFrom": "", "visitCnt": ""}
    await hub.broadcast("reserv_updated", reserv_dict)
    return JSONResponse(content={"message": "성공적으로 저장되었습니다."})


@app.post("/login")
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(default="/success"),
    db: AsyncSession = Depends(get_db),
):
    query = text("""
        SELECT userNo, userName, userRole
        FROM voteUser
        WHERE userId = :username AND userPasswd = password(:password)
    """)
    result = await db.execute(query, {"username": username, "password": password})
    user = result.fetchone()
    if user is None:
        return templates.TemplateResponse(
            "login/login.html",
            {"request": request, "error": "Invalid credentials", "next": next},
            status_code=401,
        )
    query2 = text("""
        UPDATE voteUser
        SET loginStamp = :now, logoutStamp = NULL
        WHERE userNo = :userNo
    """)
    await db.execute(query2, {"now": datetime.now(), "userNo": user[0]})
    await db.commit()
    request.session["vote_user_No"] = user[0]
    request.session["vote_user_Name"] = user[1]
    request.session["vote_user_Role"] = user[2]
    if not next.startswith("/"):
        next = "/success"
    return RedirectResponse(url=next, status_code=303)


@app.get("/logout")
async def logout(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        user_No = request.session.get("vote_user_No")
        query2 = text("UPDATE voteUser SET logoutStamp = :now WHERE userNo = :userNo")
        await db.execute(query2, {"now": datetime.now(), "userNo": user_No})
        await db.commit()
        request.session.clear()  # 세션 삭제
        return RedirectResponse(url="/")
    except Exception as e:
        return RedirectResponse(url="/", status_code=303)


@app.get("/reservation", response_class=HTMLResponse)
async def reservations(request: Request, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    reservs = await get_reservations(candino,db)
    return templates.TemplateResponse("reserv/resume.html", {"request": request, "reservations": reservs})


@app.get("/eventcal", response_class=HTMLResponse)
async def eventcal(request: Request, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    reservs = await get_reservations(candino,db)
    return templates.TemplateResponse("reserv/eventcal.html", {"request": request, "reservations": reservs})


@app.get("/circle_reservs/{circleno}")
async def circle_reservs(circleno: int, db: AsyncSession = Depends(get_db)):
    rows = await get_circle_reserv(circleno, db)
    return rows


@app.get("/reserv_new/{dateno}", response_class=HTMLResponse)
async def new_reservations(request: Request, dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    clubs = await get_clublist(db)
    return templates.TemplateResponse("reserv/new_reserv.html", {"request": request, "candino": candino, "dateno": dateno, "clubs": clubs})


@app.get("/event_new/{dateno}", response_class=HTMLResponse)
async def new_event(request: Request, dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    clubs = await get_clublist(db)
    return templates.TemplateResponse("reserv/new_event.html", {"request": request, "candino": candino, "dateno": dateno, "clubs": clubs})

@app.post("/reserv_canc/{reservno}")
async def cancel_reservations(reservno: int, db: AsyncSession = Depends(get_db)):
    try:
        query = text("""
            update voteReserv
            set modDate = :now, attrib = :attr
            where reservNo = :reservno
        """)
        await db.execute(query, {
            "now": datetime.now(),
            "attr": "XXXCAXXXNC",
            "reservno": reservno,
        })
        await db.commit()
        reserv_dict = {"reservNo": reservno, "reservFrom":'' , "visitCnt": ''}
        await hub.broadcast("reserv_deleted", reserv_dict)
        return JSONResponse({"canceled": True})
    except Exception as e:
        return JSONResponse({"canceled": False, "error": str(e)}, status_code=500)

@app.post("/event_canc/{eventno}")
async def cancel_event(eventno: int, db: AsyncSession = Depends(get_db)):
    try:
        query = text("""
            update voteEvent
            set modDate = :now, attrib = :attr
            where eventNo = :eventno
        """)
        await db.execute(query, {
            "now": datetime.now(),
            "attr": "XXXCAXXXNC",
            "eventno": eventno,
        })
        await db.commit()
        event_dict = {"eventNo": eventno, "eventFrom":'' , "visitCnt": ''}
        await hub.broadcast("event_deleted", event_dict)
        return JSONResponse({"canceled": True})
    except Exception as e:
        return JSONResponse({"canceled": False, "error": str(e)}, status_code=500)


@app.post("/reserv_arrv/{reservno}")
async def arrive_reservations(reservno: int, db: AsyncSession = Depends(get_db)):
    try:
        query = text("""
            update voteReserv
            set modDate = :now, attrib = :attr
            where reservNo = :reservno
        """)
        await db.execute(query, {
            "now": datetime.now(),
            "attr": "1111111111",
            "reservno": reservno,
        })
        await db.commit()
        reserv_dict = {"reservNo": reservno, "reservFrom":'' , "visitCnt": ''}
        await hub.broadcast("reserv_updated", reserv_dict)
        return JSONResponse({"arrived": True})
    except Exception as e:
        return JSONResponse({"arrived": False, "error": str(e)}, status_code=500)


@app.post("/reserv_arrv_cancl/{reservno}")
async def cancl_arrive_reservations(reservno: int, db: AsyncSession = Depends(get_db)):
    try:
        query = text("""
            update voteReserv
            set modDate = :now, attrib = :attr
            where reservNo = :reservno
        """)
        await db.execute(query, {
            "now": datetime.now(),
            "attr": "1000010000",
            "reservno": reservno,
        })
        await db.commit()
        reserv_dict = {"reservNo": reservno, "reservFrom":'' , "visitCnt": ''}
        await hub.broadcast("reserv_updated", reserv_dict)
        return JSONResponse({"arrived": True})
    except Exception as e:
        return JSONResponse({"arrived": False, "error": str(e)}, status_code=500)


@app.get("/reserv_newclub/{clubno}/{dateno}", response_class=HTMLResponse)
async def new_reservations_club(request: Request,clubno:int ,dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    cmembers = await get_clubmembers(clubno,db)
    reservs = await get_club_reserv(clubno,db)
    return templates.TemplateResponse("reserv/new_reserv_club.html", {"request": request, "candino": candino, "dateno": dateno, "clubno": clubno, "cmembers": cmembers, "reservs": reservs})


@app.get("/reserv_newcircle/{dateno}", response_class=HTMLResponse)
async def new_reservations_circle(request: Request,dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    members = await get_distmembers(db)
    circlelist = await get_circlelist(db)
    return templates.TemplateResponse("reserv/new_reserv_cirl.html", {"request": request, "candino": candino, "dateno": dateno, "members": members, "circles": circlelist})


@app.get("/event_newclub/{clubno}/{dateno}", response_class=HTMLResponse)
async def new_eventclubs(request: Request,clubno:int ,dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    cmembers = await get_clubmembers(clubno,db)
    reservs = await get_club_reserv(clubno,db)
    return templates.TemplateResponse("reserv/new_event_club.html", {"request": request, "candino": candino, "dateno": dateno, "clubno": clubno, "cmembers": cmembers, "reservs": reservs})


@app.get("/event_newcircle/{dateno}", response_class=HTMLResponse)
async def new_eventclicle(request: Request,dateno: str, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    members = await get_distmembers(db)
    circlelist = await get_circlelist(db)
    return templates.TemplateResponse("reserv/new_event_cirl.html", {"request": request, "candino": candino, "dateno": dateno, "members": members, "circles": circlelist})


@app.get("/history", response_class=HTMLResponse)
async def history(request: Request):
    hist_dir = "static/assets/hist"
    def natural_sort_key(s):
        return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]
    def get_images(prefix):
        if not os.path.exists(hist_dir):
            return []
        valid_exts = ('.png', '.jpg', '.jpeg', '.gif', '.webp')
        files = [f for f in os.listdir(hist_dir) if f.startswith(prefix) and f.lower().endswith(valid_exts)]
        files.sort(key=natural_sort_key)
        return [f"/static/assets/hist/{f}" for f in files]
    h01_images = get_images("h1-")
    h02_images = get_images("h2-")
    h03_images = get_images("h3-")
    h04_images = get_images("h4-")
    h05_images = get_images("h5-")
    h06_images = get_images("h6-")
    h07_images = get_images("h7-")
    if not h01_images:
        h01_images = ["https://dummyimage.com/800x500/343a40/6c757d"]
    if not h02_images:
        h02_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]
    if not h03_images:
        h03_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]
    if not h04_images:
        h04_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]
    if not h05_images:
        h05_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]
    if not h06_images:
        h06_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]
    if not h07_images:
        h07_images = ["https://dummyimage.com/800x500/5c2a8a/ffffff"]

    context = {
        "request": request,
        "h01_images": h01_images,
        "h02_images": h02_images,
        "h03_images": h03_images,
        "h04_images": h04_images,
        "h05_images": h05_images,
        "h06_images": h06_images,
        "h07_images": h07_images
    }
    return templates.TemplateResponse("history/projects.html", context)


@app.get("/guestbook", response_class=HTMLResponse)
async def guestbook(request: Request):
    hist_dir = "static/img/gstbook"
    def natural_sort_key(s):
        return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]
    grouped_images = defaultdict(list)
    if os.path.exists(hist_dir):
        valid_exts = ('.png', '.jpg', '.jpeg', '.gif', '.webp')
        # gstb- 로 시작하고 유효한 확장자를 가진 파일만 필터링
        files = [f for f in os.listdir(hist_dir) if f.startswith("gstb-") and f.lower().endswith(valid_exts)]
        for f in files:
            parts = f.split('-')
            if len(parts) >= 2:
                date_str = parts[1]
                grouped_images[date_str].append(f"/static/img/gstbook/{f}")
    for date_str in grouped_images:
        grouped_images[date_str].sort(key=natural_sort_key)
    sorted_dates = sorted(grouped_images.keys(), reverse=True)
    guestbook_data = []
    for date_str in sorted_dates:
        guestbook_data.append({
            "date": date_str,
            "images": grouped_images[date_str]
        })
    if not guestbook_data:
        guestbook_data = [
            {
                "date": "등록된 방명록 없음",
                "images": ["https://dummyimage.com/800x500/343a40/ffffff&text=No+Images"]
            }
        ]
    context = {
        "request": request,
        "guestbook_data": guestbook_data
    }
    return templates.TemplateResponse("history/guestbook.html", context)


@app.get("/success", response_class=HTMLResponse)
async def success(request: Request):
    return templates.TemplateResponse(
        "index/index.html", {"request": request, "session": dict(request.session)}
    )


@app.get("/noname", response_class=HTMLResponse)
async def noname(request: Request):
    return templates.TemplateResponse(
        "index/index.html", {"request": request, "user_No": request.session.get("user_No")}
    )


@app.get("/view_visitors", response_class=HTMLResponse)
async def view_visitors(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    candino = get_candi_no()
    reservs = await get_reservations(candino, db)
    return templates.TemplateResponse("view/template_candi.html", {"request": request, "session": dict(request.session), "reservations": reservs})


@app.get("/view_reservdtl/{reservno}", response_class=HTMLResponse)
async def view_reservdtl(request: Request,reservno:int ,db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    reserv_dtl = await get_reserv_dtl(reservno, db)
    cmembers = await get_clubmembers(reserv_dtl["clubNo"], db)
    visitors = await get_visitors(reservno, db)
    photo_dir = Path("static/img/event_photos")
    files = sorted(photo_dir.glob(f"{reservno}-*.jpg"))
    event_photos = [f"/static/img/event_photos/{p.name}" for p in files]
    return templates.TemplateResponse("view/reserv_dtl.html", {"request": request, "reserv": reserv_dtl, "visitors": visitors,"event_photos": event_photos, "cmembers": cmembers})


@app.get("/view_reservdtl_candi/{reservno}", response_class=HTMLResponse)
async def view_reservdtl_candi(request: Request,reservno:int ,db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    candino = get_candi_no()
    reserv_dtl = await get_reserv_dtl(reservno, db)
    circleno = reserv_dtl["circleNo"]
    clubno = reserv_dtl["clubNo"]
    cmembers = await get_clubmembers(clubno, db) if clubno else []
    if clubno:
        clubdtl = await get_club_dtl(clubno, db)
    else:
        clubdtl = []
    visitors = await get_visitors(reservno, db)
    notes = await get_notelist("CANDI", db)
    photo_dir = Path("static/img/event_photos")
    files = sorted(photo_dir.glob(f"{reservno}-*.jpg"))
    event_photos = [f"/static/img/event_photos/{p.name}" for p in files]
    return templates.TemplateResponse("view/reserv_dtl_candi.html", {"request": request, "reserv": reserv_dtl, "visitors": visitors,"event_photos": event_photos, "clubdtl": clubdtl, "notes":notes, "cmembers":cmembers})


@app.get("/view_reservdtl_candi2/{reservno}", response_class=HTMLResponse)
async def view_reservdtl_candi2(request: Request,reservno:int ,db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    candino = get_candi_no()
    reserv_dtl = await get_reserv_dtl(reservno, db)
    circleno = reserv_dtl["circleNo"]
    clubno = reserv_dtl["clubNo"]
    cmembers = await get_clubmembers(clubno, db) if clubno else []
    if clubno:
        clubdtl = await get_club_dtl(clubno, db)
    else:
        clubdtl = []
    visitors = await get_visitors(reservno, db)
    notes = await get_notelist("CANDI", db)
    photo_dir = Path("static/img/event_photos")
    files = sorted(photo_dir.glob(f"{reservno}-*.jpg"))
    event_photos = [f"/static/img/event_photos/{p.name}" for p in files]
    return templates.TemplateResponse("view/reserv_dtl_candi2.html", {"request": request, "reserv": reserv_dtl, "visitors": visitors,"event_photos": event_photos, "clubdtl": clubdtl, "notes":notes, "cmembers":cmembers})


@app.get("/view_clubdtl_candi/{clubno}", response_class=HTMLResponse)
async def view_clubdtl_candi(request: Request,clubno:int ,db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    candino = get_candi_no()
    cmembers = await get_clubmembers(clubno, db) if clubno else []
    if clubno:
        clubdtl = await get_club_dtl(clubno, db)
    else:
        clubdtl = []
    notes = await get_notelist("CANDI", db)
    return templates.TemplateResponse("view/club_dtl_candi.html", {"request": request, "clubdtl": clubdtl, "notes":notes, "cmembers":cmembers})


@app.get("/view_reservdtl_aide/{reservno}", response_class=HTMLResponse)
async def view_reservdtl_aide(request: Request,reservno:int ,db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    candino = get_candi_no()
    reserv_dtl = await get_reserv_dtl(reservno, db)
    circleno = reserv_dtl["circleNo"]
    clubno = reserv_dtl["clubNo"]
    if clubno :
        clubdtl = await get_club_dtl(clubno, db)
    if circleno :
        clubdtl = []
    visitors = await get_visitors(reservno, db)
    notes = await get_notelist("AIDE", db)
    photo_dir = Path("static/img/event_photos")
    files = sorted(photo_dir.glob(f"{reservno}-*.jpg"))
    event_photos = [f"/static/img/event_photos/{p.name}" for p in files]
    return templates.TemplateResponse("view/reserv_dtl_aide.html", {"request": request, "reserv": reserv_dtl, "visitors": visitors,"event_photos": event_photos, "clubdtl": clubdtl, "notes":notes})


@app.get("/view_reservsimple/{reservno}", response_class=HTMLResponse)
async def view_visitorssimple(request: Request,reservno:int ,db: AsyncSession = Depends(get_db)):
    reserv_dtl = await get_reserv_dtl(reservno, db)
    visitors = await get_visitors(reservno, db)
    return templates.TemplateResponse("view/reserv_simple.html", {"request": request, "reserv": reserv_dtl, "visitors": visitors})


@app.get("/viewer/candi_view", response_class=HTMLResponse)
async def view_candi(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    rows = await get_apireserv(db)
    result = []
    for row in rows:
        dt = row[4]
        reserv_from = dt.isoformat(timespec="minutes") if hasattr(dt, "isoformat") else str(dt)
        result.append({
            "reservNo": row[0],
            "reservFrom": reserv_from,
            "visitCnt": row[7],
            "reservMemo": row[8],
            "visitorName": (row[12] or row[13]) or "",
            "attrib": row[11],
        })
    return templates.TemplateResponse(
        "templete/candi_view.html",
        {"request": request, "reservs": result},
    )


@app.get("/viewer/club_view", response_class=HTMLResponse)
async def view_club(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    rows = await get_apireserv(db)
    clubs = await get_clublist(db)
    clubs_data = []
    for row in clubs:
        clubs_data.append({
            "clubNo": row.clubNo,  # 혹은 row[0]
            "clubName": row.clubName,  # 혹은 row[1]
        })
    result = []
    for row in rows:
        dt = row[4]
        reserv_from = dt.isoformat(timespec="minutes") if hasattr(dt, "isoformat") else str(dt)
        result.append({
            "reservNo": row[0],
            "reservFrom": reserv_from,
            "visitCnt": row[7],
            "reservMemo": row[8],
            "visitorName": (row[12] or row[13]) or "",
            "clubNo": row[2],
            "attrib": row[11],
        })
    return templates.TemplateResponse(
        "templete/club_view.html",
        {"request": request, "reservs": result, "clubs": clubs_data},
    )


@app.get("/viewer/aide_view", response_class=HTMLResponse)
async def view_aide(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    rows = await get_apireserv(db)
    result = []
    for row in rows:
        dt = row[4]
        reserv_from = dt.isoformat(timespec="minutes") if hasattr(dt, "isoformat") else str(dt)
        result.append({
            "reservNo": row[0],
            "reservFrom": reserv_from,
            "visitCnt": row[7],
            "reservMemo": row[8],
            "visitorName": (row[12] or row[13]) or "",
            "attrib": row[11],
        })
    return templates.TemplateResponse(
        "templete/aide_view.html",
        {"request": request, "reservs": result},
    )


@app.get("/viewer/history_view", response_class=HTMLResponse)
async def view_history(request: Request, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    reservs = await get_reservations(candino, db)
    return templates.TemplateResponse("templete/history_view.html", {"request": request, "reservations": reservs})


@app.get("/viewer/vision_view", response_class=HTMLResponse)
async def view_vision(request: Request, db: AsyncSession = Depends(get_db)):
    candino = get_candi_no()
    reservs = await get_reservations(candino, db)
    return templates.TemplateResponse("templete/vision_view.html", {"request": request, "reservations": reservs})


@app.get("/viewer/schedule_today", response_class=HTMLResponse)
async def view_today(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    rows = await get_apireserv(db)
    result = []
    for row in rows:
        dt = row[4]
        reserv_from = dt.isoformat(timespec="minutes") if hasattr(dt, "isoformat") else str(dt)
        result.append({
            "reservNo": row[0],
            "reservFrom": reserv_from,
            "visitCnt": row[7],
            "reservMemo": row[8],
            "visitorName": (row[12] or row[13]) or "",
            "attrib": row[11],
        })
    return templates.TemplateResponse(
        "templete/sched_today.html",
        {"request": request, "reservs": result},
    )


@app.get("/viewer/schedule_week", response_class=HTMLResponse)
async def view_week(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    rows = await get_apireserv(db)
    result = []
    for row in rows:
        dt = row[4]
        reserv_from = dt.isoformat(timespec="minutes") if hasattr(dt, "isoformat") else str(dt)
        result.append({
            "reservNo": row[0],
            "reservFrom": reserv_from,
            "visitCnt": row[7],
            "reservMemo": row[8],
            "visitorName": (row[12] or row[13]) or "",
            "attrib": row[11],
        })
    return templates.TemplateResponse(
        "templete/sched_week.html",
        {"request": request, "reservs": result},
    )


@app.post("/api/eventphotoupload/{eventNo}")
async def upload_event_photo(eventNo: int, photo: UploadFile = File(...)):
    if photo.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Unsupported content type: {photo.content_type}")
    ext = EXT_BY_CONTENT_TYPE.get(photo.content_type, "")
    if not ext:
        raise HTTPException(status_code=415, detail="Unsupported content type (no extension mapping)")
    idx = 1
    while True:
        filename = f"{eventNo}-{idx}{ext}"
        save_path = PHOTO_DIR / filename
        if not save_path.exists():
            break
        idx += 1
    try:
        with save_path.open("wb") as buffer:
            shutil.copyfileobj(photo.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")
    url_path = f"/static/img/event_photos/{filename}"
    return {"eventNo": eventNo, "filename": filename, "contentType": photo.content_type, "savedPath": str(save_path), "url": url_path}


@app.post("/api/guestbookupload/{gdate}/{eventNo}")
async def upload_guestbook(eventNo: int,gdate:str, photo: UploadFile = File(...)):
    if photo.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Unsupported content type: {photo.content_type}")
    ext = EXT_BY_CONTENT_TYPE.get(photo.content_type, "")
    if not ext:
        raise HTTPException(status_code=415, detail="Unsupported content type (no extension mapping)")
    idx = 1
    while True:
        filename = f"gstb-{gdate}-{eventNo}-{idx}{ext}"
        save_path = GSTB_DIR / filename
        if not save_path.exists():
            break
        idx += 1
    try:
        with save_path.open("wb") as buffer:
            shutil.copyfileobj(photo.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")
    url_path = f"/static/img/gstbook/{filename}"
    return {"eventNo": eventNo, "filename": filename, "contentType": photo.content_type, "savedPath": str(save_path), "url": url_path}


@app.post("/insert_newcircle")
async def insert_circ(
    request: Request,
    circlename: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db)
):
    try:
        name = circlename.strip()
        if not name:
            raise HTTPException(status_code=400, detail="circlename is empty")
        query = text("""
            INSERT INTO lionsCircle (circleName, circleType)
            VALUES (:circlename, 'VOTEC')
        """)
        await db.execute(query, {"circlename": name})
        await db.commit()
        return {"inserted": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to insert new circle: {e}")


@app.post("/reg_reserv/{clubNo}", response_model=RegReservOut)
async def reg_reserv(clubNo: int, payload: RegReservIn, db: AsyncSession = Depends(get_db)):
    if payload.visitorCount != len(payload.memberNos):
        raise HTTPException(status_code=400, detail="visitorCount와 선택 인원 수가 다릅니다.")
    if payload.visitorCount <= 0:
        raise HTTPException(status_code=400, detail="방문 회원을 1명 이상 선택하세요.")
    try:
        reserv_from_dt = dateno_time_to_datetime(payload.dateno, payload.visitTime)
        vr = VoteReserv(
            clubNo=clubNo,
            circleNo=None,
            reservFrom=reserv_from_dt,
            visitorCount=payload.visitorCount,
            reservMemo=payload.reservMemo,
        )
        db.add(vr)
        await db.flush()
        db.add_all([VisitMembers(reservNo=vr.reservNo, memberNo=mn) for mn in payload.memberNos])
        await db.commit()
        reserv_dict = {"reservNo": vr.reservNo, "reservFrom": vr.reservFrom, "visitCnt": vr.visitorCount}
        await hub.broadcast("reserv_created", reserv_dict)
        return RegReservOut(reservNo=vr.reservNo)
    except ValueError as ve:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        print(e)
        await db.rollback()
        raise HTTPException(status_code=500, detail="DB 저장 중 오류가 발생했습니다.")


@app.post("/reg_reservc/{circleNo}", response_model=RegReservOut)
async def reg_reservc(circleNo: int, payload: RegReservIn, db: AsyncSession = Depends(get_db)):
    if payload.visitorCount != len(payload.memberNos):
        raise HTTPException(status_code=400, detail="visitorCount와 선택 인원 수가 다릅니다.")
    if payload.visitorCount <= 0:
        raise HTTPException(status_code=400, detail="방문 회원을 1명 이상 선택하세요.")
    try:
        reserv_from_dt = dateno_time_to_datetime(payload.dateno, payload.visitTime)
        vr = VoteReserv(
            circleNo=circleNo,
            clubNo=None,
            reservFrom=reserv_from_dt,
            visitorCount=payload.visitorCount,
            reservMemo=payload.reservMemo,
        )
        db.add(vr)
        await db.flush()
        db.add_all([VisitMembers(reservNo=vr.reservNo, memberNo=mn) for mn in payload.memberNos])
        await db.commit()
        reserv_dict = {"reservNo": vr.reservNo, "reservFrom": vr.reservFrom, "visitCnt": vr.visitorCount}
        await hub.broadcast("reserv_created", reserv_dict)
        return RegReservOut(reservNo=vr.reservNo)
    except ValueError as ve:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        print(e)
        await db.rollback()
        raise HTTPException(status_code=500, detail="DB 저장 중 오류가 발생했습니다.")

@app.get("/circles")
async def get_circles(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(text("""
        SELECT circleNo, circleName
        FROM lionsCircle
        WHERE circleType = 'VOTEC'
        ORDER BY circleName
    """))).all()
    return [{"id": r[0], "name": r[1]} for r in rows]


@app.get("/api/get_reserv")
async def get_reserv(db: AsyncSession = Depends(get_db)):
    try:
        rows = await get_apireserv(db)
        result = [{"reservNo": row[0], "reservFrom": row[4], "visitCnt": row[7], "reservMemo": row[8], "visitorName": (row[12] or row[13]), "status": row[11]} for row in rows]
    except Exception as e:
        print(e)
        result = []
    finally:
        return {"reservs": result}


@app.get("/scribe01", response_class=HTMLResponse)
async def scribe01(
        request: Request,
        reservno: int = Query(...),
        photo: List[str] = Query(default=[]),
        phrase: List[str] = Query(default=[]),
        db: AsyncSession = Depends(get_db),
):
    photo_data = []
    for i in range(min(len(photo), 2)):
        p_url = photo[i]
        # phrase 리스트가 photo보다 짧을 경우를 대비한 안전 처리
        p_phrase = phrase[i] if i < len(phrase) else ""
        if not p_url.startswith("/static/"):
            p_url = "/static/img/event_photos/default.jpg"
        photo_data.append({"url": p_url, "phrase": p_phrase})
    if not photo_data:
        photo_data = [{"url": "/static/img/event_photos/default.jpg", "phrase": ""}]
    reserv = await get_reserv_dtl(reservno, db)
    return templates.TemplateResponse(
        "templete/scribe01.html",
        {
            "request": request,
            "photo_data": photo_data,
            "reserv": reserv
        },
    )


@app.get("/scribe02", response_class=HTMLResponse)
async def scribe02(
        request: Request,
        reservno: int = Query(...),
        photo: List[str] = Query(default=[]),
        phrase: List[str] = Query(default=[]),
        db: AsyncSession = Depends(get_db),
):
    photo_data = []
    for i in range(min(len(photo), 2)):
        p_url = photo[i]
        p_phrase = phrase[i] if i < len(phrase) else ""
        if not p_url.startswith("/static/"):
            p_url = "/static/img/event_photos/default.jpg"
        photo_data.append({"url": p_url, "phrase": p_phrase})
    if not photo_data:
        photo_data = [{"url": "/static/img/event_photos/default.jpg", "phrase": ""}]
    reserv = await get_reserv_dtl(reservno, db)
    return templates.TemplateResponse(
        "templete/scribe02.html",
        {
            "request": request,
            "photo_data": photo_data,
            "reserv": reserv
        },
    )


@app.get("/contact", response_class=HTMLResponse)
async def contact(request: Request):
    return templates.TemplateResponse(
        "manage/contact.html", {"request": request}
    )


@app.get("/mculture", response_class=HTMLResponse)
async def mculture(request: Request):
    return templates.TemplateResponse(
        "history/mculture.html", {"request": request}
    )


@app.api_route("/insert_contact/", methods=["POST"])
async def insertcontact(request: Request, db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    doctitle = form_data.get("dtitle")
    docconts = form_data.get("dcontent")
    dwriter1 = form_data.get("dwriter1")
    dwriter2 = form_data.get("dwriter2")
    query = text(
        "INSERT INTO voteContact (contactTitle, contactContent, writerRank, writerName) values (:doctitle,:docconts,:dwriter1,:dwriter2) "
    )
    await db.execute(query, {"doctitle": doctitle, "docconts": docconts,
                             "dwriter1": dwriter1, "dwriter2": dwriter2})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": "/"})

@app.api_route("/club_infoadd/{clubno}", methods=["POST"])
async def insertinfo(request: Request,clubno ,db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    info = form_data.get("clubaddinfo")
    query = text(
        "UPDATE voteClubaddinfo set attrib = :att , modDate = :nowt where clubNo = :clubno and infoType = :infotype "
    )
    await db.execute(query, {"att": "XXXUPXXXUP", "nowt": datetime.now(),"clubno":clubno,"infotype":"AINFO"})
    await db.commit()
    ql = text("INSERT INTO voteClubaddinfo (clubNo, infoContent, infoType) values (:clubno,:infoc,'AINFO')")
    await db.execute(ql, {"clubno": clubno, "infoc": info})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": "/manage_clubs"})

@app.api_route("/insert_note/", methods=["POST"])
async def insertnote(request: Request, db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    doctitle = form_data.get("dtitle")
    docconts = form_data.get("dcontent")
    ntype = form_data.get("ntype")
    query = text(
        "INSERT INTO voteNote (noteTitle, noteContents, noteType) values (:doctitle,:docconts,:ntype) "
    )
    await db.execute(query, {"doctitle": doctitle, "docconts": docconts,"ntype":ntype})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": "/"})


@app.api_route("/update_note/{noteno}", methods=["POST"])
async def updatenote(request: Request,noteno:int ,db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    doctitle = form_data.get("dtitle")
    docconts = form_data.get("dcontent")
    ntype = form_data.get("ntype")
    rdir = ""
    query = text(
        "UPDATE voteNote set noteTitle = :doctitle, noteContents = :docconts where noteNo = :noteno"
    )
    await db.execute(query, {"doctitle": doctitle, "docconts": docconts,"noteno":noteno})
    await db.commit()
    if ntype == 'CANDI':
        rdir = "/notelist_candi"
    else:
        rdir = "/notelist_aide"
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": rdir})


@app.api_route("/done_contact/{contactno}", methods=["POST"])
async def donecontact(request: Request,contactno:int ,db: AsyncSession = Depends(get_db)):
    query = text(
        "UPDATE voteContact set attrib = :upd , modDate = :now where contactNo = :contactno "
    )
    await db.execute(query, {"upd": '1DONE1DONE', "now": datetime.now(), "contactno": contactno})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": "/contact_list"})


@app.get("/contact_list", response_class=HTMLResponse)
async def contact_list(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    contacts = await get_contactlist(db)
    return templates.TemplateResponse(
        "manage/contact_list.html", {"request": request, "contacts": contacts}
    )


@app.get("/notelist_candi", response_class=HTMLResponse)
async def candinote_list(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    notes = await get_notelist("CANDI", db)
    return templates.TemplateResponse(
        "manage/candinote_list.html", {"request": request, "contacts": notes}
    )


@app.get("/notelist_aide", response_class=HTMLResponse)
async def aidenote_list(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    notes = await get_notelist("AIDE", db)
    return templates.TemplateResponse(
        "manage/aidenote_list.html", {"request": request, "notes": notes}
    )


@app.get("/newnote", response_class=HTMLResponse)
async def newnote(request: Request, ntype: Optional[str] = None):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    ntype = ntype or request.query_params.get("ntype")
    return templates.TemplateResponse("manage/newnote.html", {"request": request, "ntype": ntype}
                                      )


@app.post("/uploadmphoto/{memberno}")
async def upload_logoimage(request: Request, memberno: int, file: UploadFile = File(...),
                           db: AsyncSession = Depends(get_db)):
    try:
        if not file.content_type.startswith('image/'):
            raise HTTPException(status_code=400, detail="File type not supported.")
        contents = await file.read()
        contents = await resize_image_if_needed(contents, max_bytes=102400)
        await save_memberPhoto(contents, memberno)
        return RedirectResponse(f"/edit_member/{memberno}", status_code=303)
    except Exception as e:
        print(f"Error: {e}")
        return RedirectResponse(f"/edit_member/{memberno}", status_code=303)


@app.get("/contact_detail/{contactno}", response_class=HTMLResponse)
async def contact_dtl(request: Request, contactno: int, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    contact = await get_contactdtl(contactno, db)
    return templates.TemplateResponse(
        "manage/contact_detail.html", {"request": request, "contact": contact}
    )


@app.get("/note_detail/{noteno}", response_class=HTMLResponse)
async def note_dtl(request: Request, noteno: int, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    contact = await get_notedtl(noteno, db)
    return templates.TemplateResponse(
        "manage/note_detail.html", {"request": request, "notedtl": contact}
    )


@app.get("/manage_mst", response_class=HTMLResponse)
async def managemst(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/manage_mster.html",
                                      {"request": request, "session": dict(request.session)})


@app.get("/manage_cmembers", response_class=HTMLResponse)
async def managecmembers(request: Request, clubno: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    clubs = await get_clublist(db)
    return templates.TemplateResponse("manage/manage_clubmembers.html", {
        "request": request,
        "session": dict(request.session),
        "clubs": clubs,
        "clubno": clubno
    })


@app.get("/manage_clubs", response_class=HTMLResponse)
async def manageclubs(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    clubs = await get_clublist(db)
    return templates.TemplateResponse("manage/manage_clubs.html", {
        "request": request,
        "session": dict(request.session),
        "clubs": clubs,
    })


@app.get("/new_member", response_class=HTMLResponse)
async def new_member_page(request: Request, club_id: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    clubs = await get_clublist(db)
    ranks = await get_ranklist(db)
    return templates.TemplateResponse("manage/new_member.html", {
        "request": request,
        "session": dict(request.session),
        "clubs": clubs,
        "ranks": ranks,
        "club_id": club_id
    })


@app.get("/edit_member/{memberno}", response_class=HTMLResponse)
async def edit_member_page(request: Request, memberno: Optional[int] = None, club_id: Optional[int] = None,
                    db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    clubs = await get_clublist(db)
    ranks = await get_ranklist(db)
    member = await get_memberdtl(memberno, db)
    return templates.TemplateResponse("manage/edit_member.html", {
        "request": request,
        "session": dict(request.session),
        "clubs": clubs,
        "ranks": ranks,
        "memberdtl": member,
        "club_id": club_id
    })


@app.get("/edit_club/{clubno}", response_class=HTMLResponse)
async def edit_club_page(request: Request, clubno: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    clubdtl = await get_clubdtl(clubno, db)
    return templates.TemplateResponse("manage/edit_club.html", {
        "request": request,
        "session": dict(request.session), "clubdtl": clubdtl
    })


@app.api_route("/member_insert/", methods=["POST"])
async def insert_member(request: Request, db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    membername = form_data.get("membername")
    clubno = form_data.get("memberclub")
    rankno = form_data.get("memberrank")
    query = text(
        "INSERT INTO lionsMember (memberName, clubNo, rankNo) values (:mname,:mclub,:mrank) "
    )
    await db.execute(query, {"mname": membername, "mclub": clubno,
                             "mrank": rankno})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": f"/manage_cmembers?clubno={clubno}"})


@app.api_route("/member_update/{memberno}", methods=["POST"])
async def update_member(request: Request, memberno: int, db: AsyncSession = Depends(get_db)):
    form_data = await request.form()
    membername = form_data.get("membername")
    clubno = form_data.get("memberclub")
    rankno = form_data.get("memberrank")
    query = text(
        "UPDATE lionsMember SET memberName = :mname, clubNo = :mclub, rankNo = :mrank where memberNo = :memberno "
    )
    await db.execute(query, {"mname": membername, "mclub": clubno, "mrank": rankno, "memberno": memberno})
    await db.commit()
    return JSONResponse(content={"message": "성공적으로 저장되었습니다.", "redirect_url": f"/manage_cmembers?clubno={clubno}"})


@app.get("/api/clubmembers/{clubno}")
async def api_get_clubmembers(clubno: int, db: AsyncSession = Depends(get_db)):
    members = await get_clubmembers(clubno, db)
    result = []
    for m in members:
        result.append({
            "memberNo": m[0],
            "memberName": m[1],
            "rankNo": m[2],
            "rankTitlekor": m[3] if m[3] else "-",
            "clubNo": m[4]
        })
    return JSONResponse(content=result)


@app.post("/api/save_memo")
async def save_memo(request: MemoRequest):
    try:
        header, encoded = request.image.split(",", 1)
        image_data = base64.b64decode(encoded)
        save_dir = "static/img/memo"
        os.makedirs(save_dir, exist_ok=True)
        file_path = os.path.join(save_dir, f"{request.reservNo}.png")
        with open(file_path, "wb") as f:
            f.write(image_data)

        return {"status": "success", "message": "Memo saved successfully"}

    except Exception as e:
        return {"status": "error", "message": str(e)}


# 클럽 메모용 데이터 모델
class ClubMemoData(BaseModel):
    clubNo: str
    image: str


@app.post("/api/save_cmemo")
async def save_cmemo(data: ClubMemoData):
    try:
        # base64 이미지 데이터 분리 (data:image/png;base64, 이후의 문자열)
        image_data = data.image.split(",")[1]
        # 저장할 폴더 경로 설정 (cmemo 폴더)
        save_dir = "static/img/cmemo"
        # 폴더가 없으면 생성
        if not os.path.exists(save_dir):
            os.makedirs(save_dir)
        # 파일명은 클럽번호.png 로 저장
        file_path = os.path.join(save_dir, f"{data.clubNo}.png")
        # base64 디코딩 후 파일 쓰기
        with open(file_path, "wb") as f:
            f.write(base64.b64decode(image_data))
        return {"message": "Success"}
    except Exception as e:
        return {"message": "Error", "details": str(e)}


@app.get("/manage_ephoto", response_class=HTMLResponse)
async def manage_ephoto(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/manage_ephoto.html", {"request": request})


@app.get("/manage_gstbook", response_class=HTMLResponse)
async def manage_gstbook(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/manage_gstbook.html", {"request": request})


@app.get("/api/ephoto/events")
async def get_ephoto_events(db: AsyncSession = Depends(get_db)):
    photo_dir = Path("static/img/event_photos")
    if not photo_dir.exists():
        return JSONResponse([])
    event_nos = set()
    for file in photo_dir.iterdir():
        if file.is_file() and "-" in file.name:
            try:
                event_no = int(file.name.split("-")[0])
                event_nos.add(event_no)
            except ValueError:
                continue

    if not event_nos:
        return JSONResponse([])
    query = text("""
                 SELECT a.reservNo, a.reservFrom, b.circleName, c.clubName
                 FROM voteReserv a
                          LEFT JOIN lionsCircle b ON a.circleNo = b.circleNo
                          LEFT JOIN lionsClub c ON a.clubNo = c.clubNo
                 WHERE a.reservNo IN :event_nos
                 ORDER BY a.reservFrom DESC
                 """)
    result = await db.execute(query, {"event_nos": tuple(event_nos)})
    rows = result.fetchall()

    events = []
    for row in rows:
        dt = row[1]
        dt_str = dt.strftime("%Y-%m-%d %H:%M") if hasattr(dt, "strftime") else str(dt)
        name = row[2] or row[3] or "알 수 없음"
        events.append({
            "reservNo": row[0],
            "label": f"[{dt_str}] {name} (예약번호: {row[0]})"
        })

    return JSONResponse(events)


@app.get("/api/gstbook/events")
async def get_gstbook_events(db: AsyncSession = Depends(get_db)):
    gstbook_dir = Path("static/img/gstbook")
    if not gstbook_dir.exists():
        return JSONResponse([])
    event_nos = set()
    for file in gstbook_dir.iterdir():
        if file.is_file() and "-" in file.name:
            try:
                event_no = int(file.name.split("-")[2])
                event_nos.add(event_no)
            except ValueError:
                continue
    if not event_nos:
        return JSONResponse([])
    query = text("""
                 SELECT a.reservNo, a.reservFrom, b.circleName, c.clubName
                 FROM voteReserv a
                          LEFT JOIN lionsCircle b ON a.circleNo = b.circleNo
                          LEFT JOIN lionsClub c ON a.clubNo = c.clubNo
                 WHERE a.reservNo IN :event_nos
                 ORDER BY a.reservFrom DESC
                 """)
    result = await db.execute(query, {"event_nos": tuple(event_nos)})
    rows = result.fetchall()
    events = []
    for row in rows:
        dt = row[1]
        dt_str = dt.strftime("%Y-%m-%d %H:%M") if hasattr(dt, "strftime") else str(dt)
        name = row[2] or row[3] or "알 수 없음"
        events.append({
            "reservNo": row[0],
            "label": f"[{dt_str}] {name} (예약번호: {row[0]})"
        })
    return JSONResponse(events)


@app.get("/api/ephoto/photos/{reserv_no}")
async def get_ephoto_photos(reserv_no: int):
    photo_dir = Path("static/img/event_photos")
    if not photo_dir.exists():
        return JSONResponse([])
    photos = []
    for file in photo_dir.glob(f"{reserv_no}-*.*"):
        if file.suffix.lower() in [".jpg", ".jpeg", ".png", ".webp"]:
            photos.append({
                "filename": file.name,
                "url": f"/static/img/event_photos/{file.name}"
            })
    photos.sort(key=lambda x: x["filename"])
    return JSONResponse(photos)


@app.get("/api/gstbook/photos/{reserv_no}")
async def get_gstbook_photos(reserv_no: int):
    gstbook_dir = Path("static/img/gstbook")
    if not gstbook_dir.exists():
        return JSONResponse([])

    photos = []
    for file in gstbook_dir.glob(f"gstb-*-{reserv_no}-*.*"):
        if file.suffix.lower() in [".jpg", ".jpeg", ".png", ".webp"]:
            photos.append({
                "filename": file.name,
                "url": f"/static/img/gstbook/{file.name}"
            })

    photos.sort(key=lambda x: x["filename"])
    return JSONResponse(photos)



@app.delete("/api/ephoto/photos/{filename}")
async def delete_ephoto(filename: str):
    file_path = Path("static/img/event_photos") / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        file_path.unlink()
        return JSONResponse({"success": True})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/gstbook/photos/{filename}")
async def delete_gstbook(filename: str):
    file_path = Path("static/img/gstbook") / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        file_path.unlink()  # 파일 삭제
        return JSONResponse({"success": True})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/ephoto/photos/{filename}/rotate")
async def rotate_ephoto(filename: str):
    file_path = Path("static/img/event_photos") / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        rotate_method = getattr(getattr(Image, 'Transpose', Image), 'ROTATE_270', Image.ROTATE_270)
        with Image.open(file_path) as img:
            rotated = img.transpose(rotate_method)
            rotated.load()
        rotated.save(file_path)

        import time
        return JSONResponse({
            "success": True,
            "url": f"/static/img/event_photos/{filename}?t={int(time.time())}"
        })
    except Exception as e:
        logger.error(f"Error rotating event photo {filename}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/gstbook/photos/{filename}/rotate")
async def rotate_guestbook(filename: str):
    file_path = Path("static/img/gstbook") / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        rotate_method = getattr(getattr(Image, 'Transpose', Image), 'ROTATE_270', Image.ROTATE_270)
        with Image.open(file_path) as img:
            rotated = img.transpose(rotate_method)
            rotated.load()
        rotated.save(file_path)

        import time
        return JSONResponse({
            "success": True,
            "url": f"/static/img/gstbook/{filename}?t={int(time.time())}"
        })
    except Exception as e:
        logger.error(f"Error rotating guestbook photo {filename}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/upload_ephoto", response_class=HTMLResponse)
async def upload_ephoto_page(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/upload_ephoto.html", {"request": request})

@app.get("/upload_gstbook", response_class=HTMLResponse)
async def upload_gstbook(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/upload_gstbook.html", {"request": request})


@app.get("/api/distmembers")
async def api_get_distmembers(db: AsyncSession = Depends(get_db)):
    members = await get_distmembers(db)
    result = []
    for m in members:
        result.append({
            "id": m[0],
            "name": m[1],
            "position": m[4] if m[4] else "",
            "club_name": m[5]
        })
    return JSONResponse(content=result)

@app.get("/select_gstbook", response_class=HTMLResponse)
async def select_gstbook(request: Request):
    gstbook_dir = Path("static/img/gstbook")
    dates = set()

    if gstbook_dir.exists():
        for file in gstbook_dir.iterdir():
            # 파일명이 gstb- 로 시작하는 파일만 처리
            if file.is_file() and file.name.startswith("gstb-"):
                parts = file.name.split("-")
                if len(parts) >= 2:
                    date_str = parts[1]  # {gdate} 추출
                    dates.add(date_str)

    sorted_dates = sorted(list(dates), reverse=True)

    return templates.TemplateResponse(
        "history/gstbook_date_select.html",
        {"request": request, "dates": sorted_dates}
    )


@app.get("/tileview_gstbook/{gdate}", response_class=HTMLResponse)
async def tileview_gstbook(request: Request, gdate: str):
    gstbook_dir = Path("static/img/gstbook")
    images = []

    if gstbook_dir.exists():
        valid_exts = ('.png', '.jpg', '.jpeg', '.gif', '.webp')
        for file in gstbook_dir.iterdir():
            if file.is_file() and file.name.startswith(f"gstb-{gdate}-") and file.name.lower().endswith(valid_exts):
                images.append(f"/static/img/gstbook/{file.name}")

    def natural_sort_key(s):
        return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]

    images.sort(key=natural_sort_key)

    return templates.TemplateResponse(
        "history/gstbook_tileview.html",
        {"request": request, "date": gdate, "images": images}
    )


# 1. 프론트엔드 페이지를 렌더링하는 라우터
@app.get("/upload_members", response_class=HTMLResponse)
async def upload_members_page(request: Request, db: AsyncSession = Depends(get_db)):
    if not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("manage/upload_members.html", {"request": request})


# 2. 원본 파일명 그대로 /static/img/members 에 저장하는 API
@app.post("/api/memberphotoupload")
async def upload_member_photo_batch(photo: UploadFile = File(...)):
    if photo.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Unsupported content type: {photo.content_type}")

    # 원본 파일명 사용
    filename = photo.filename
    save_path = Path(MEMBERPHOTO_DIR) / filename

    # 디렉토리가 없으면 생성
    os.makedirs(MEMBERPHOTO_DIR, exist_ok=True)

    try:
        with save_path.open("wb") as buffer:
            shutil.copyfileobj(photo.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")

    url_path = f"/static/img/members/{filename}"
    return {"filename": filename, "url": url_path}


@app.get("/new_page", response_class=HTMLResponse)
async def new_page(request: Request, db: AsyncSession = Depends(get_db)):
    if get_mode() != 1 and not request.session.get("vote_user_No"):
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse("mypage/index.html", {"request": request})


# ==============================================================
# 디지털 명함 (반응형 프로필 + vCard + QR/NFC + PWA)
# ==============================================================

def _escape_vcard_value(val: str) -> str:
    if not val:
        return ""
    return (
        str(val)
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def get_default_card_profile(request: Request) -> dict:
    base_url = str(request.base_url).rstrip("/")
    card_url = f"{base_url}/card"
    return {
        "memberNo": None,
        "isPrimary": True,
        "name": os.getenv("CARD_NAME", "전희충"),
        "displayName": os.getenv("CARD_DISPLAY_NAME", "전희충 L"),
        "org": os.getenv("CARD_ORG", "국제라이온스협회 355-A(부산)지구"),
        "club": os.getenv("CARD_CLUB", "부산세종라이온스클럽"),
        "title": os.getenv("CARD_TITLE", "2026-2027회기 제2부총재"),
        "slogan": os.getenv("CARD_SLOGAN", "봉사 · 신뢰 · 화합"),
        "phone": os.getenv("CARD_PHONE", ""),
        "email": os.getenv("CARD_EMAIL", ""),
        "website": os.getenv("CARD_WEBSITE", base_url),
        "address": os.getenv("CARD_ADDRESS", "부산광역시"),
        "photoUrl": os.getenv("CARD_PHOTO_URL", "/static/assets/hcjeon_catch.png"),
        "careers": [
            "신라대학교 명예 경영학 박사",
            "(주)대웅이티 대표이사 / 디더블유이티 대표",
            "2025-2026 지역·기획부총재회 창립회장",
            "2024-2025 지대·명예위원장회 창립회장",
            "2023-2024 총재자문회 창립회장",
        ],
        "cardUrl": card_url,
        "vcardUrl": "/card/vcard",
    }


def build_vcard_content(profile: dict) -> str:
    name = _escape_vcard_value(profile.get("name", ""))
    org_parts = [p for p in [profile.get("org"), profile.get("club")] if p]
    org = _escape_vcard_value(" / ".join(org_parts))
    title = _escape_vcard_value(profile.get("title", ""))
    slogan = profile.get("slogan", "")
    note_text = f"{slogan} | {profile.get('cardUrl', '')}".strip(" |")

    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"N;CHARSET=UTF-8:{name};;;;",
        f"FN;CHARSET=UTF-8:{_escape_vcard_value(profile.get('displayName') or profile.get('name', ''))}",
    ]
    if org:
        lines.append(f"ORG;CHARSET=UTF-8:{org}")
    if title:
        lines.append(f"TITLE;CHARSET=UTF-8:{title}")
    if profile.get("phone"):
        lines.append(f"TEL;TYPE=CELL,VOICE:{profile['phone']}")
    if profile.get("email"):
        lines.append(f"EMAIL;TYPE=INTERNET,WORK:{profile['email']}")
    if profile.get("address"):
        lines.append(f"ADR;CHARSET=UTF-8;TYPE=WORK:;;{_escape_vcard_value(profile['address'])};;;;")
    if profile.get("cardUrl"):
        lines.append(f"URL:{profile['cardUrl']}")
    if note_text:
        lines.append(f"NOTE;CHARSET=UTF-8:{_escape_vcard_value(note_text)}")
    lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


async def get_member_card_profile(member_no: int, db: AsyncSession, request: Request) -> Optional[dict]:
    query = text(
        """
        SELECT a.memberNo, a.memberName, c.clubName, b.rankTitlekor
        FROM lionsMember a
        LEFT JOIN lionsRank b ON a.rankNo = b.rankNo
        LEFT JOIN lionsClub c ON a.clubNo = c.clubNo
        WHERE a.memberNo = :memberno
        """
    )
    result = await db.execute(query, {"memberno": member_no})
    row = result.fetchone()
    if not row:
        return None

    m_no, m_name, club_name, rank_title = row[0], row[1], row[2] or "", row[3] or "라이온"
    photo_file = Path(MEMBERPHOTO_DIR) / f"mphoto_{m_no}.png"
    photo_url = f"/static/img/members/mphoto_{m_no}.png" if photo_file.exists() else "/static/img/members/defaultphoto.png"
    base_url = str(request.base_url).rstrip("/")

    return {
        "memberNo": m_no,
        "isPrimary": False,
        "name": m_name,
        "displayName": f"{m_name} L",
        "org": "국제라이온스협회 355-A(부산)지구",
        "club": club_name,
        "title": rank_title,
        "slogan": "We Serve · 봉사 · 신뢰 · 화합",
        "phone": "",
        "email": "",
        "website": base_url,
        "address": "부산광역시",
        "photoUrl": photo_url,
        "careers": [
            f"소속 클럽: {club_name}" if club_name else "국제라이온스협회 355-A(부산)지구",
            f"직책: {rank_title}",
        ],
        "cardUrl": f"{base_url}/card/{m_no}",
        "vcardUrl": f"/card/{m_no}/vcard",
    }


@app.get("/sw.js")
async def service_worker():
    sw_path = Path("static/sw.js")
    if not sw_path.exists():
        raise HTTPException(status_code=404, detail="Service worker not found")
    return FileResponse(
        sw_path,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/card", response_class=HTMLResponse)
async def digital_card_primary(request: Request):
    profile = get_default_card_profile(request)
    return templates.TemplateResponse("view/digital_card.html", {"request": request, "profile": profile})


@app.get("/card/vcard")
async def download_primary_vcard(request: Request):
    profile = get_default_card_profile(request)
    vcf = build_vcard_content(profile)
    filename = f"{profile['name']}_디지털명함.vcf"
    encoded = quote(filename)
    return Response(
        content=vcf.encode("utf-8"),
        media_type="text/vcard; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"card.vcf\"; filename*=UTF-8''{encoded}"},
    )


@app.get("/card/{member_no}", response_class=HTMLResponse)
async def digital_card_member(request: Request, member_no: int, db: AsyncSession = Depends(get_db)):
    profile = await get_member_card_profile(member_no, db, request)
    if not profile:
        raise HTTPException(status_code=404, detail="회원 정보를 찾을 수 없습니다.")
    return templates.TemplateResponse("view/digital_card.html", {"request": request, "profile": profile})


@app.get("/card/{member_no}/vcard")
async def download_member_vcard(request: Request, member_no: int, db: AsyncSession = Depends(get_db)):
    profile = await get_member_card_profile(member_no, db, request)
    if not profile:
        raise HTTPException(status_code=404, detail="회원 정보를 찾을 수 없습니다.")
    vcf = build_vcard_content(profile)
    filename = f"{profile['name']}_디지털명함.vcf"
    encoded = quote(filename)
    return Response(
        content=vcf.encode("utf-8"),
        media_type="text/vcard; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"member_{member_no}.vcf\"; filename*=UTF-8''{encoded}"},
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
    )
