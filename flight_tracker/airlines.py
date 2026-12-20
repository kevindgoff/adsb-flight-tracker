"""Turn a flight number people use (UA1234, DL 567) into the callsign
aircraft broadcast (UAL1234, DAL567).

Regional flights sold as United Express, Delta Connection or American Eagle
usually broadcast the operating carrier's callsign with a different number
(SkyWest, Republic and so on). For those, add the tail number instead.
"""
import re
from typing import Optional

IATA_TO_ICAO = {
    "UA": "UAL", "DL": "DAL", "AA": "AAL", "WN": "SWA", "B6": "JBU",
    "AS": "ASA", "NK": "NKS", "F9": "FFT", "G4": "AAY", "SY": "SCX",
    "HA": "HAL", "MX": "MXY", "XP": "CXP", "AC": "ACA", "WS": "WJA",
    "BA": "BAW", "LH": "DLH", "AF": "AFR", "KL": "KLM", "VS": "VIR",
    "EI": "EIN", "LX": "SWR", "OS": "AUA", "SK": "SAS", "TK": "THY",
    "EK": "UAE", "QR": "QTR", "EY": "ETD", "ET": "ETH", "SA": "SAA",
    "AV": "AVA", "CM": "CMP", "AM": "AMX", "Y4": "VOI", "IB": "IBE",
    "TP": "TAP", "AZ": "ITY", "LO": "LOT", "SN": "BEL", "NH": "ANA",
    "JL": "JAL", "KE": "KAL", "OZ": "AAR", "CA": "CCA", "MU": "CES",
    "CX": "CPA", "SQ": "SIA", "AI": "AIC", "OO": "SKW", "YX": "RPA",
    "9E": "EDV", "MQ": "ENY", "OH": "JIA", "PT": "PDT", "YV": "ASH",
    "ZW": "AWI", "QX": "QXE", "C5": "UCA", "G7": "GJS", "5X": "UPS",
    "FX": "FDX",
}

_FLIGHT_RE = re.compile(r"^\s*([A-Z0-9]{2,3}?)\s*0*(\d{1,4}[A-Z]?)\s*$")


def to_callsign(flight: str) -> Optional[str]:
    """'UA 1234' -> 'UAL1234'; 'DAL567' -> 'DAL567'. None if it doesn't look like a flight."""
    f = flight.strip().upper().replace("-", "")
    m = re.match(r"^([A-Z]{3})0*(\d{1,4}[A-Z]?)$", f)
    if m:  # already an ICAO callsign
        return m.group(1) + m.group(2)
    m = _FLIGHT_RE.match(f)
    if not m:
        return None
    code, number = m.group(1), m.group(2)
    icao = IATA_TO_ICAO.get(code)
    if icao is None:
        return None
    return icao + number
