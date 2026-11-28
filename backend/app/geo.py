"""Справочник аэропортов и подбор городов рядом / далеко (порт логики ELR Finder).

data/airports.json: [[iata, lat, lon, country, size(1|2), name], ...], 3 244 записи.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "airports.json"

METRO: dict[str, str] = {
    "NYC": "JFK LGA EWR", "LON": "LHR LGW STN LTN LCY SEN", "PAR": "CDG ORY BVA", "CHI": "ORD MDW",
    "WAS": "IAD DCA BWI", "TYO": "NRT HND", "OSA": "KIX ITM UKB", "MIL": "MXP LIN BGY", "ROM": "FCO CIA",
    "MOW": "SVO DME VKO ZIA", "STO": "ARN BMA NYO", "SEL": "ICN GMP", "BJS": "PEK PKX", "SHA": "PVG SHA",
    "BUE": "EZE AEP", "SAO": "GRU CGH VCP", "RIO": "GIG SDU", "YTO": "YYZ YTZ", "YMQ": "YUL", "HOU": "IAH HOU",
    "DTT": "DTW", "DFW": "DFW DAL", "IST": "IST SAW", "JKT": "CGK HLP", "BKK": "BKK DMK", "DXB": "DXB DWC",
    "MEX": "MEX NLU", "REK": "KEF RKV", "TPE": "TPE TSA", "SPK": "CTS OKD", "NGO": "NGO NKM", "EAP": "BSL MLH",
    "BHZ": "CNF PLU",
}  # fmt: skip

HUBS = (
    "ATL DFW DEN ORD LAX JFK LAS MCO MIA CLT SEA PHX EWR SFO IAH BOS FLL MSP LGA DTW PHL SLC BWI DCA SAN IAD TPA "
    "BNA AUS HNL MDW DAL STL PDX MSY RDU SJC SMF SAT MCI CLE PIT IND CMH CVG OAK RSW ANC "
    "LHR CDG AMS FRA IST MAD BCN MUC FCO LGW DUB ZRH CPH PMI OSL ARN VIE LIS BRU DUS ATH MAN HEL MXP GVA HAM BER "
    "WAW PRG EDI NCE ORY LYS BUD OTP SOF KRK BHX GLA STR CGN NAP VCE BLQ MRS TLS AGP ALC OPO SVQ VLC BIO KEF RIX "
    "TLL VNO BEG ZAG KBP KIV SKG HER "
    "DXB DOH AUH TLV JED RUH CAI AMM BEY BAH KWI MCT CMN ADD NBO JNB CPT LOS ACC "
    "HND NRT ICN PVG PEK PKX CAN HKG SIN BKK KUL CGK DEL BOM TPE MNL KIX SZX CTU BLR HYD MAA SGN HAN CCU CMB KTM "
    "DAC ISB KHI LHE TAS ALA "
    "YYZ YVR YUL YYC YOW YEG YHZ MEX CUN GDL MTY PTY BOG LIM SCL GRU GIG EZE UIO SJO SJU SDQ MDE SYD MEL BNE PER "
    "AKL ADL CHC"
).split()

# Мега-хабы: с них много конкурирующих economy-тарифов обратно (для fake return).
MEGA = (
    "DXB DOH IST AUH LHR CDG AMS FRA MAD JFK LAX ATL ORD DFW MIA BOG LIM PTY GRU MEX SCL EZE YYZ SIN HKG ICN "
    "NRT HND DEL BOM JNB ADD CAI TLV JED RUH SYD"
).split()

# Disconnected ELR: короткие economy-перелёты крупных перевозчиков по регионам.
REGION_PAIRS: dict[str, list[tuple[str, str]]] = {
    region: [tuple(p.split("-")) for p in pairs.split()]  # type: ignore[misc]
    for region, pairs in {
        "la": "CUN-GRU MEX-BOG PTY-LIM BOG-GRU CUN-BOG MEX-LIM",
        "eu": "LON-PAR LON-DUB MAD-BCN LIS-MAD LON-AMS HEL-STO",
        "me": "DOH-DXB DOH-AMM DOH-BAH DOH-MCT DOH-KWI DXB-RUH",
        "as": "BKK-SIN HKG-TPE SIN-KUL HKG-MNL TYO-SEL BKK-HKG",
        "na": "MIA-NYC LAX-SFO NYC-YTO DFW-CHI BOS-WAS SEA-YVR",
    }.items()
}

_HUBRANK = {h: i for i, h in enumerate(HUBS)}
_MEGARANK = {h: i for i, h in enumerate(MEGA)}
_CITY: dict[str, str] = {a: c for c, airports in METRO.items() for a in airports.split()}
_FIRST: dict[str, str] = {c: airports.split()[0] for c, airports in METRO.items()}


def city_of(code: str) -> str:
    """Аэропорт -> код города (LHR -> LON), иначе сам код."""
    return _CITY.get(code, code)


def miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    r = math.pi / 180
    d_lat, d_lon = (b[0] - a[0]) * r, (b[1] - a[1]) * r
    h = math.sin(d_lat / 2) ** 2 + math.cos(a[0] * r) * math.cos(b[0] * r) * math.sin(d_lon / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


class AirportIndex:
    def __init__(self, rows: Iterable[list[object]]) -> None:
        self._rows: list[tuple[str, float, float, str, int]] = []
        self._by_code: dict[str, tuple[float, float, str]] = {}
        for code, lat, lon, country, size, *_ in rows:
            row = (str(code), float(lat), float(lon), str(country), int(size))  # type: ignore[arg-type]
            self._rows.append(row)
            self._by_code[row[0]] = (row[1], row[2], row[3])

    @classmethod
    def load(cls, path: Path = DATA_FILE) -> AirportIndex:
        with path.open(encoding="utf-8") as fh:
            return cls(json.load(fh))

    def coords(self, code: str) -> tuple[float, float, str] | None:
        return self._by_code.get(code) or self._by_code.get(_FIRST.get(code, ""))

    def _pick(self, anchor: str, candidates: list[tuple[str, float, float, str, int]], n: int) -> list[str]:
        seen, out = {city_of(anchor)}, []
        for row in candidates:
            c = city_of(row[0])
            if c in seen:
                continue
            seen.add(c)
            out.append(c)
            if len(out) >= n:
                break
        return out

    def near(self, anchor: str, n: int = 7, radius: float = 2000) -> list[str]:
        """Хабы в радиусе (по важности), затем крупные аэропорты по расстоянию."""
        a = self.coords(anchor)
        if a is None:
            return []
        in_r = [r for r in self._rows if city_of(r[0]) != city_of(anchor) and miles(a[:2], r[1:3]) <= radius]
        hubs = sorted((r for r in in_r if r[0] in _HUBRANK), key=lambda r: _HUBRANK[r[0]])
        big = sorted((r for r in in_r if r[0] not in _HUBRANK and r[4] == 2), key=lambda r: miles(a[:2], r[1:3]))
        return self._pick(anchor, hubs + big, n)

    def far(self, anchor: str, n: int = 4, radius: float = 2000) -> list[str]:
        """Хабы между радиусом и 1,75 радиуса, мега-хабы первыми."""
        a = self.coords(anchor)
        if a is None:
            return []
        in_r = [r for r in self._rows if r[0] in _HUBRANK and radius < miles(a[:2], r[1:3]) <= radius * 1.75]
        in_r.sort(key=lambda r: _MEGARANK.get(r[0], 1000 + _HUBRANK[r[0]]))
        return self._pick(anchor, in_r, n)

    def other_country(self, anchor: str, n: int = 2, radius: float = 2000) -> list[str]:
        """Хабы в радиусе, но в другой стране (MEX, YYZ для DFW)."""
        a = self.coords(anchor)
        if a is None:
            return []
        in_r = [r for r in self._rows if r[0] in _HUBRANK and r[3] != a[2] and miles(a[:2], r[1:3]) <= radius]
        in_r.sort(key=lambda r: _MEGARANK.get(r[0], 1000 + _HUBRANK[r[0]]))
        return self._pick(anchor, in_r, n)


@lru_cache
def default_index() -> AirportIndex:
    return AirportIndex.load()
