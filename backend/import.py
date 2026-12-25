import os
import csv
from pathlib import Path
from dotenv import load_dotenv
import logging
from lxml import etree
import requests
import database_config as db
import time
import re

# load environment variables
load_dotenv()

# logger
logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# SRU setup
SRU_BASE = "https://sru.bsz-bw.de/cbss!xpn=online"
SRU_USER = os.getenv("SRU_USER")
SRU_PASS = os.getenv("SRU_PASS")
SRU_DELAY_MS = float(os.getenv("SRU_DELAY_MS", 250))/1000
SRU_MAX_ATTEMPTS = 3
import_flag = os.environ.get("SKIP_IMPORT", "false").lower()

# path setup
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
kartenPath = os.path.join(BASE_DIR, os.getenv("kartenPath", "data/kartendaten.csv"))
punktePath = os.path.join(BASE_DIR, os.getenv("punktePath", "data/punktedaten.csv"))
env_path = Path(BASE_DIR) / ".env"

coordinate_logger = logging.getLogger(f"{__name__}.coordinates")
coordinate_logger.setLevel(logging.WARNING)
coordinate_logger.propagate = False
if not coordinate_logger.handlers:
    coordinate_log_path = Path(BASE_DIR) / "data" / "coordinate_errors.log"
    coordinate_handler = logging.FileHandler(coordinate_log_path, encoding="utf-8")
    coordinate_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s:%(name)s:%(message)s")
    )
    coordinate_logger.addHandler(coordinate_handler)

errors_logger = logging.getLogger(f"{__name__}.errors")
errors_logger.setLevel(logging.ERROR)
errors_logger.propagate = False
if not errors_logger.handlers:
    errors_log_path = Path(BASE_DIR) / "data" / "errors.log"
    errors_handler = logging.FileHandler(errors_log_path, encoding="utf-8")
    errors_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s:%(name)s:%(message)s")
    )
    errors_logger.addHandler(errors_handler)

# get XML-Record from SRU API from BSZ
def fetch_SRU_record(ppn):
    params = {
        "version": "1.1",
        "operation": "searchRetrieve",
        "maximumRecords": "1",
        "recordSchema": "picaxml",
        "x-username": SRU_USER,
        "x-password": SRU_PASS,
        "query": f"pica.ppn={ppn}"

    }
    started_at = time.monotonic()
    logger.info("SRU-Anfrage für IDN %s gestartet", ppn)
    for attempt in range(1, SRU_MAX_ATTEMPTS + 1):
        try:
            response = requests.get(SRU_BASE, params=params, timeout=(10, 30))
            response.raise_for_status()
            break
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as error:
            if attempt == SRU_MAX_ATTEMPTS:
                logger.error(
                    "SRU-Anfrage für IDN %s nach %s Versuchen fehlgeschlagen: %s",
                    ppn, SRU_MAX_ATTEMPTS, error
                )
                raise

            retry_delay = attempt
            logger.warning(
                "SRU-Anfrage für IDN %s fehlgeschlagen (%s); neuer Versuch in %s Sekunden (%s/%s)",
                ppn, error, retry_delay, attempt, SRU_MAX_ATTEMPTS
            )
            time.sleep(retry_delay)
    # logger.info("SRU-Anfrage für IDN %s dauerte %.2f Sekunden", ppn, time.monotonic() - started_at)
    time.sleep(SRU_DELAY_MS)
    return response.content

def log_unmapped_fields(idn, fields):
    for tag, occurrence, field_content in fields:
        errors_logger.error(
            "IDN %s: Feld nicht im Mapping (MARC-Feld %s/%s): %s",
            idn or "unbekannt", tag, occurrence, field_content
        )

# main function: imports map data and points data and imports them to the database if not already existing
def importMapsData():
    logger.info("Starte mit dem Laden der Kartendaten")
    # Karten
    if kartenPath and import_flag in ("maps", "false"):
        with open(kartenPath, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f, delimiter=",")
            counter = 0
            for zeile in reader:
                # check, ob Datensatz bereits existiert
                if not db.database_entry_exists(zeile["idn"], None, None):
                    xml_from_sru = fetch_SRU_record(zeile["idn"])
                    parsed_data = parse_pica_record_maps(xml_from_sru)
                    db.write_to_table_maps(parsed_data)
                    counter += 1
            logger.info(f"{counter} Karten-IDNs wurden verarbeitet")
    elif not kartenPath:
        logger.info("Kartenpfad nicht vorhanden.")
    elif import_flag == "points":
        logger.info("Trigger für Kartenimport nicht gewählt.")
    # Punkte
    if punktePath and import_flag in ("points", "false"):
        logger.info("Starte mit dem Laden der Punktdaten")
        with open(punktePath, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f, delimiter=",")
            counter = 0
            for zeile in reader:
                # check, ob Datensatz bereits existiert
                if not db.database_entry_exists(zeile["idn"], zeile["Breitengrad"], zeile["Längengrad"]):
                    xml_from_sru = fetch_SRU_record(zeile["idn"])
                    parsed_data = parse_pica_record_points(xml_from_sru)
                    parsed_data["breitengrad"] = zeile["Breitengrad"]
                    parsed_data["laengengrad"] = zeile["Längengrad"]
                    db.write_to_table_points(parsed_data)
                    counter += 1
            logger.info(f"{counter} Punkt-IDNs wurden verarbeitet")
    elif not punktePath:
        logger.info("Punktepfad nicht vorhanden.")
    elif import_flag == "maps":
        logger.info("Trigger für Punkteimport nicht gewählt.")
    logger.info("Import abgeschlossen hurray")
    return

# parser for XML file to db ready Dict
def parse_pica_record_points(xml):
    tree = etree.fromstring(xml)

    # zu extrahierende Felder
    FIELD_MAP = {
        ("003@", "00"): "idn",
        ("021A", "00"): "titel",  
        ("011@", "00"): "jahr",
        ("039B", "00"): "reihe",
        ("031A", "00"): "fundstelle"
    }

    result = {
        "idn": None,
        "titel": None,
        "jahr": None,
        "breitengrad": None,
        "laengengrad": None,
        "reihe": None,
        "fundstelle": None
    }
    unmapped_fields = []

    for df in tree.xpath("//*[local-name()='datafield']"):
        tag = df.get("tag")
        occ = df.get("occurrence") or "00"

        # passenden Ziel-Key ermitteln: erst exakt (tag, occ), sonst (tag, None)
        target_key = FIELD_MAP.get((tag, occ)) or FIELD_MAP.get((tag, None))
        # ignore, wenn kein match
        if target_key is None:
            unmapped_fields.append(
                (tag, occ, etree.tostring(df, encoding="unicode"))
            )
            continue

        subfields = {
            sf.get("code"): sf.text
            for sf in df.xpath("*[local-name()='subfield']")
        }

        if target_key == "idn":
            result["idn"] = subfields.get("0")

        elif target_key == "titel":
            result["titel"] = subfields.get("a")

        elif target_key == "jahr":
            result["jahr"] = subfields.get("a")
        
        elif target_key == "reihe":
            # alles ab Unterfeld $g abschneiden
            text = subfields.get("8")
            gekuerzt = text.split("$g")[0]
            result["reihe"] = gekuerzt
        
        elif target_key == "fundstelle":
            teile = []
            if subfields.get("d"):
                teile.append(f"Band {subfields['d']}")
            if subfields.get("j"):
                teile.append(f"Jahr {subfields['j']}")
            if subfields.get("h"):
                teile.append(f"Seiten {subfields['h']}")
            result["fundstelle"] = ", ".join(teile)

    log_unmapped_fields(result["idn"], unmapped_fields)
    return result

# parser for XML file to db ready Dict
def parse_pica_record_maps(xml):
    # Filter nach idn (003@/00.0), Titel (021A/00.a), Herausgeber (028A.8, 029A.8), Jahr (011@/00.a), Maßstab (035E/00.a), Koordinaten (west, ost, nord, sued, 035G/00.a-d)
    tree = etree.fromstring(xml)

    # zu extrahierende Felder
    FIELD_MAP = {
        ("003@", "00"): "idn",
        ("021A", "00"): "titel",
        ("033A", "00"): "herausgeber",   
        ("011@", "00"): "jahr",
        ("035E", "00"): "massstab",
        ("035G", "00"): "koordinaten",
    }
    
    # Instanziierung mit None Werten
    result = {
        "idn": None,
        "titel": None,
        "herausgeber": None,
        "jahr": None,
        "massstab": None,
        "breitengrad": None,
        "laengengrad": None,
        "koordinaten": {}
    }
    coordinate_warnings = []
    unmapped_fields = []
    
    for df in tree.xpath("//*[local-name()='datafield']"):
        tag = df.get("tag")
        occ = df.get("occurrence") or "00"

        # passenden Ziel-Key ermitteln: erst exakt (tag, occ), sonst (tag, None)
        target_key = FIELD_MAP.get((tag, occ)) or FIELD_MAP.get((tag, None))
        # ignore, wenn kein match
        if target_key is None:
            unmapped_fields.append(
                (tag, occ, etree.tostring(df, encoding="unicode"))
            )
            continue

        subfields = {
            sf.get("code"): sf.text
            for sf in df.xpath("*[local-name()='subfield']")
        }

        if target_key == "idn":
            result["idn"] = subfields.get("0")

        elif target_key == "titel":
            result["titel"] = subfields.get("a")

        elif target_key == "jahr":
            result["jahr"] = subfields.get("a")

        elif target_key == "massstab":
            result["massstab"] = subfields.get("a")

        elif target_key == "herausgeber":
            result["herausgeber"] = subfields.get("n")

        elif target_key == "koordinaten":
            coordinate_fields = {
                "a": "west",
                "b": "ost",
                "c": "nord",
                "d": "sued",
            }
            result["koordinaten"] = {}
            for code, direction in coordinate_fields.items():
                raw_coordinate = subfields.get(code)
                parsed_coordinate = parse_pica_coordinated(raw_coordinate)
                result["koordinaten"][direction] = parsed_coordinate
                if code in subfields and parsed_coordinate is None:
                    coordinate_warnings.append((tag, occ, code, raw_coordinate))

            unexpected_subfields = {
                code: value
                for code, value in subfields.items()
                if code not in coordinate_fields
            }
            if unexpected_subfields or not any(code in subfields for code in coordinate_fields):
                unmapped_fields.append(
                    (tag, occ, etree.tostring(df, encoding="unicode"))
                )

    for tag, occ, code, raw_coordinate in coordinate_warnings:
        coordinate_logger.warning(
            "IDN %s: Koordinate nicht erkannt: MARC-Feld %s/%s, Unterfeld $%s=%r",
            result["idn"], tag, occ, code, raw_coordinate
        )

    log_unmapped_fields(result["idn"], unmapped_fields)
    return result

def parse_pica_coordinated(raw):
    if not raw:
        return None

    DEGREE_COORD_PATTERN = re.compile(r"\A\[?\s*([NSEWO])\s*(\d{3})\s*\]?\Z", re.IGNORECASE)
    degree_match = DEGREE_COORD_PATTERN.fullmatch(raw.strip())
    if degree_match:
        hemisphere, degrees = degree_match.groups()
        value = float(degrees)
        if hemisphere.upper() in ("S", "W"):
            value = -value
        return value

    COORD_PATTERN = re.compile(r"\A\[?\s*([NSEWO])\s*(\d+)\s+(\d+)(?:\s+(\d+))?\s*\]?\Z", re.IGNORECASE)
    match = COORD_PATTERN.fullmatch(raw.strip())
    if not match:
        return None

    hemisphere, degrees, minutes, seconds = match.groups()
    value = int(degrees) + int(minutes) / 60
    if seconds is not None:
        value += int(seconds) / 3600

    if hemisphere.upper() in ("S", "W"):
        value = -value

    return value

if __name__ == "__main__":
    # setup
    logger.info(f"Los gehts...")
    db.database_configuration()

    # idn = 1919885218
    # print(parse_pica_record_maps(fetch_SRU_record(idn)))
    # print(db.read_from_database(1938354303))
    if not env_path.exists():
        logger.info(".env file nicht vorhanden")
    else:
        importMapsData()



    

