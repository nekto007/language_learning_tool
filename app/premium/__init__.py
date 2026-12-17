"""Paid access ("premium"): entitlements, configurable gates and the /premium page."""
from flask import Blueprint

premium_bp = Blueprint('premium', __name__)

from app.premium import models as models
from app.premium import routes as routes
