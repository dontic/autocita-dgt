"""Parse and validate what users type into the bot.

Each parser returns the cleaned value or raises ValueError with a message for the user.
"""

import re
import unicodedata
from datetime import date, datetime, time

DNI_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
DNI_REGEX = re.compile(r"^(\d{8})([A-Z])$")
NIE_REGEX = re.compile(r"^([XYZ])(\d{7})([A-Z])$")
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d")
TIME_REGEX = re.compile(r"^(\d{1,2})[:.h](\d{2})$")


def parse_name(text: str) -> str:
    name = " ".join(text.split())
    if not name:
        raise ValueError("No puede estar vacío.")
    if len(name) > 100:
        raise ValueError("Es demasiado largo.")
    return name


def parse_dni(text: str) -> str:
    """A DNI (12345678Z) or NIE (X1234567L) with a valid check letter."""
    value = re.sub(r"[\s.-]", "", text).upper()
    if match := DNI_REGEX.match(value):
        number, letter = match.groups()
    elif match := NIE_REGEX.match(value):
        prefix, digits, letter = match.groups()
        number = str("XYZ".index(prefix)) + digits
    else:
        raise ValueError(
            "Eso no parece un DNI ni un NIE. Ejemplos: 12345678Z, X1234567L."
        )
    if DNI_LETTERS[int(number) % 23] != letter:
        raise ValueError("La letra no corresponde al número. Revísalo, por favor.")
    return value


def parse_email(text: str) -> str:
    value = text.strip()
    if not EMAIL_REGEX.match(value):
        raise ValueError("Eso no parece un correo electrónico.")
    return value


def parse_date(text: str) -> date:
    value = text.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Envía la fecha como DD/MM/AAAA, por ejemplo 15/01/2027.")


def parse_time(text: str) -> time:
    """A time of day like 9:30, 09:30 or 9.30."""
    match = TIME_REGEX.match(text.strip().lower())
    if match and int(match[1]) < 24 and int(match[2]) < 60:
        return time(int(match[1]), int(match[2]))
    raise ValueError("Envía la hora como HH:MM, por ejemplo 09:30.")


def normalize(text: str) -> str:
    """Lowercase and strip accents, for accent-insensitive matching."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))
