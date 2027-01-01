"""Economic data: stored rates and series for everyone, the EasyData account for admins."""

import logging
from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import easydata, economic_data
from ..auth_routes import require_admin
from ..database import AppSessionLocal, SessionLocal, get_app_db, get_db
from ..maintenance import maintenance

router = APIRouter()


@router.get("/api/ecodata/indicators")
def list_indicators(db: Session = Depends(get_db)):
    """Every rate and series held, with its latest value."""
    return [{**economic_data.latest_payload(item), "category": item.category,
             "value": item.value, "value_text": item.value_text,
             "checked_at": item.checked_at.isoformat() if item.checked_at else None}
            for item in economic_data.indicators(db)]


@router.get("/api/ecodata/history")
def indicator_history(id: str, db: Session = Depends(get_db)):
    """Every stored value of one indicator, oldest first.

    `holds` marks a rate stored only when it changes; its last value is in force to `known_until`.
    """
    found = next((item for item in economic_data.indicators(db) if item.key == id), None)
    if found is None:
        raise HTTPException(404, "There is no such indicator.")
    points = economic_data.history(db, found)
    until = economic_data.known_until(found, points) if found.holds else None
    return {"id": found.key, "name": found.name, "unit": found.unit, "source": found.history_source,
            "holds": found.holds, "known_until": until.isoformat() if until else None,
            "points": [[day.isoformat(), value] for day, value in points]}


# ------------------------------------------------------------------ the EasyData account


def _sync_in_background() -> None:
    def run():
        with SessionLocal() as db, AppSessionLocal() as app_db:
            try:
                easydata.sync(db, app_db)
            except easydata.EasyDataError as error:
                logging.warning("EasyData was not updated: %s", error)
            except Exception:
                logging.exception("EasyData sync failed")

    maintenance.start_thread(run)


def _refused(error: Exception, status: int = 400):
    return JSONResponse({"error": str(error)}, status_code=status)


@router.get("/api/easydata", dependencies=[Depends(require_admin)])
def easydata_status(db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    return easydata.status(app_db, db)


@router.post("/api/easydata/login", dependencies=[Depends(require_admin)])
def save_easydata_login(email: str = Body(...), password: str = Body(...),
                        db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    """Save the login and sign in with it now, so a wrong password shows here and not in a log."""
    try:
        easydata.save_login(app_db, email, password)
        easydata.renew_key(app_db)
    except ValueError as error:
        return _refused(error)
    except easydata.EasyDataError as error:
        return _refused(error, 502)
    _sync_in_background()
    return easydata.status(app_db, db)


@router.delete("/api/easydata/login", dependencies=[Depends(require_admin)])
def forget_easydata_login(db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    easydata.forget_login(app_db)
    return easydata.status(app_db, db)


@router.post("/api/easydata/key", dependencies=[Depends(require_admin)])
def save_easydata_key(key: str = Body(...), expires: date | None = Body(default=None),
                      db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    """Use a key copied from the portal."""
    try:
        easydata.save_key(app_db, key, expires)
    except ValueError as error:
        return _refused(error)
    _sync_in_background()
    return easydata.status(app_db, db)


@router.post("/api/easydata/renew", dependencies=[Depends(require_admin)])
def renew_easydata_key(db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    """Generate a new key now, replacing the one in use."""
    try:
        easydata.renew_key(app_db, renew=True)
    except easydata.EasyDataError as error:
        return _refused(error, 502)
    return easydata.status(app_db, db)


@router.post("/api/easydata/series", dependencies=[Depends(require_admin)])
def save_easydata_series(keys: list[str] = Body(..., embed=True),
                         db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    try:
        easydata.save_series(app_db, keys)
    except ValueError as error:
        return _refused(error)
    if easydata.is_configured(app_db):
        _sync_in_background()
    return easydata.status(app_db, db)


@router.post("/api/easydata/sync", dependencies=[Depends(require_admin)])
def sync_easydata(db: Session = Depends(get_db), app_db: Session = Depends(get_app_db)):
    if not easydata.is_configured(app_db):
        return _refused(ValueError("Save an EasyData login or key first."))
    _sync_in_background()
    return easydata.status(app_db, db)
