from sqlalchemy import BigInteger, Column, Date, String

from app.utils.db import db


class CountryVisitDaily(db.Model):
    """Anonymous public-page visits per day and country (one per browser session)."""

    __tablename__ = 'country_visit_daily'

    day = Column(Date, primary_key=True)
    country = Column(String(2), primary_key=True)
    visits = Column(BigInteger, nullable=False, default=0)
