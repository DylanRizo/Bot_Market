"""Sincroniza el catalogo del SGI y las fotos de Drive con el bot.

Genera los mismos artefactos que el resto del pipeline ya consume:
``ArticulosGenerados.xlsx`` y ``imagenes_productos/<FAMILIA-COLOR>/foto_N.ext``.
Una foto de color sirve para todas las tallas, asi que se guarda una sola vez y
cada talla del Excel apunta a la carpeta de su color.

Reglas (decididas por el propietario):
- solo productos activos con stock, con el precio del SGI;
- si hay precios distintos entre bodegas o precio en revision, no se publica y
  se reporta;
- fotos de Drive por ``FAMILIA-COLOR``; si no hay, respaldo con las fotos locales
  (``imagenes_productos/_fotos_locales/FAMILIA-COLOR``, o la carpeta del codigo
  anterior en instalaciones sin migrar); si tampoco hay, no se publica y se reporta.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd

from drive_photos import DrivePhoto, product_group
from marketplace_runtime import images_root
from sgi_client import PRICE_ISSUE_LABELS, CatalogItem


SCRATCH_DIR = Path(__file__).resolve().parent
INVENTORY_PATH = SCRATCH_DIR / "ArticulosGenerados.xlsx"
IMAGES_ROOT = images_root(SCRATCH_DIR)
MAPPING_PATH = SCRATCH_DIR / "sgi_codigos_anteriores.json"
REPORT_PATH = SCRATCH_DIR / "sgi_sync_report.json"
DRIVE_INDEX_PATH = SCRATCH_DIR / "sgi_drive_index.json"

EXCEL_COLUMNS = ["Titulo", "Precio", "Categoria", "Condicion", "Descripcion", "Etiqueta", "Sku", "Ubicacion", "CarpetaImg", "NombreImg"]
LOCAL_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
DEFAULT_LOCATION = "Managua, Nicaragua"
MAX_PHOTOS = 10
STAGING_NAME = ".sgi-sync-tmp"
# Que numero tiene cada foto (por contenido) en la carpeta de su color.
PHOTO_NUMBERS_NAME = ".sgi-numeros-fotos.json"
# Fotos propias guardadas en la PC, por codigo nuevo. Las carpetas de grupo de
# al lado (CMP-NEG/foto_1.jpg) las arma esta sincronizacion y se reemplazan.
LOCAL_PHOTOS_NAME = "_fotos_locales"

# Codigos de MKT-GUI-001 y de la plantilla de conteo fisico.
FAMILY_NAMES = {
    "BOL": "Bolso deportivo",
    "BSH": "Camisa Bersek",
    "BSK": "Camisa Bersek",
    "CAL": "Calcetas de compresion",
    "CHA": "Chaleco de lana sin mangas",
    "CIN": "Cinturon de gimnasio",
    "CML": "Camisa de compresion manga larga",
    "CMP": "Camisa de compresion manga corta",
    "CSM": "Camisa sin mangas",
    "DUR": "Durag",
    "ENL": "Enterizo largo deportivo",
    "ENT": "Enterizo deportivo",
    "FAL": "Falda deportiva",
    "JOG": "Pantalon jogger",
    "LEG": "Leggins deportivos",
    "MAN": "Manga para brazo",
    "MOC": "Mochila antirrobo",
    "MUN": "Munequeras deportivas",
    "ROD": "Rodilleras deportivas",
    "SHT": "Short deportivo",
    "SHYLA": "Short deportivo YoungLA",
    "STR": "Straps para gimnasio",
    "TOP": "Top deportivo",
}
COLOR_NAMES = {
    "AMA": "Amarillo",
    "AZU": "Azul",
    "BEI": "Beige",
    "BLA": "Blanco",
    "CAF": "Cafe",
    "GRI": "Gris",
    "MUL": "Multicolor",
    "NEG": "Negro",
    "ROJ": "Rojo",
    "ROS": "Rosa",
    "VAR": "Varios colores",
    "VER": "Verde",
}
COMPRESSION_LEVELS = {"15": "15-20 mmHg", "30": "20-30 mmHg"}
# Nombre de la familia cuando el codigo no trae nivel de compresion.
PLAIN_FAMILY_NAMES = {"CAL": "Calcetas"}
# El constructor de anuncios reconoce XS..XXL, UNI y X como tallas. "2XL" se
# traduce a XXL; la talla unica se omite para que el titulo quede natural.
SIZE_TITLES = {"2XL": "XXL", "U": "", "UNI": "", "X": ""}


def listing_title(item: CatalogItem) -> str:
    """``Base - Color, Talla``, el formato que entienden parse_title y grouped_title."""
    parts = item.code.split("-")
    if len(parts) < 3 or parts[0] not in FAMILY_NAMES:
        return item.name.capitalize() or item.code
    family, color_code, size = parts[0], "-".join(parts[1:-1]), parts[-1]
    base = FAMILY_NAMES[family]
    level = re.fullmatch(r"(\d+)([A-Z]+)", color_code)
    if level:
        base = f"{base} {COMPRESSION_LEVELS.get(level.group(1), level.group(1))}"
        color_code = level.group(2)
    else:
        # CAL-MUL-U no lleva nivel: son calcetas comunes, no de compresion.
        base = PLAIN_FAMILY_NAMES.get(family, base)
    color = COLOR_NAMES.get(color_code, color_code.capitalize())
    size_text = SIZE_TITLES.get(size, size)
    variant = ", ".join(value for value in (color, size_text) if value)
    return f"{base} - {variant}" if variant else base


def group_label(group: str) -> str:
    """Nombre legible del color de un grupo de fotos: ``CMP-BLA`` -> ``Blanco``."""
    parts = str(group or "").upper().split("-")
    if len(parts) < 2 or parts[0] not in FAMILY_NAMES:
        return str(group or "")
    color_code = "-".join(parts[1:])
    level = re.fullmatch(r"(\d+)([A-Z]+)", color_code)
    if level:
        color = COLOR_NAMES.get(level.group(2), level.group(2).capitalize())
        return f"{color} {COMPRESSION_LEVELS.get(level.group(1), level.group(1))}"
    return COLOR_NAMES.get(color_code, color_code.capitalize())


def photo_groups(codes: Iterable[str]) -> list[str]:
    """Modelos y colores de unas variantes, sin repetir: la misma foto sirve para
    todas las tallas, asi que ``ENL-BLA-S`` y ``ENL-BLA-M`` cuentan una vez."""
    return list(dict.fromkeys(product_group(code) for code in codes if code))


def load_mapping(path: Path = MAPPING_PATH) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key).upper(): str(value).upper() for key, value in dict(data).items() if key and value}


def build_mapping_from_workbook(path: Path) -> dict[str, str]:
    """Lee SKU INTUITIVO -> CODIGO ANTERIOR de la plantilla de conteo fisico.

    La plantilla trae un titulo antes de los encabezados, asi que se busca la
    fila que los contiene en vez de suponer que es la primera.
    """
    raw = pd.read_excel(path, header=None, dtype=str).fillna("")
    for index, row in raw.iterrows():
        labels = [plain_label(value) for value in row.tolist()]
        if "sku intuitivo" in labels and "codigo anterior" in labels:
            new_column, old_column = labels.index("sku intuitivo"), labels.index("codigo anterior")
            mapping: dict[str, str] = {}
            for _, data in raw.iloc[index + 1 :].iterrows():
                new_code, old_code = str(data.iloc[new_column]).strip().upper(), str(data.iloc[old_column]).strip().upper()
                if new_code and old_code:
                    mapping[new_code] = old_code
            return mapping
    raise ValueError("La plantilla no tiene las columnas SKU INTUITIVO y CODIGO ANTERIOR.")


def plain_label(value: Any) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return " ".join(text.lower().split())


def local_photos(group: str, images_root: Path = IMAGES_ROOT, old_code: str | None = None) -> list[Path]:
    """Fotos locales de un grupo: primero ``_fotos_locales/<grupo>``, luego la
    carpeta del codigo anterior (instalaciones que aun no consolidaron)."""
    for folder in (images_root / LOCAL_PHOTOS_NAME / group, images_root / old_code if old_code else None):
        if folder is None or not folder.is_dir():
            continue
        photos = [path for path in folder.iterdir() if path.is_file() and path.suffix.lower() in LOCAL_IMAGE_EXTENSIONS]
        if photos:
            return sorted(photos, key=local_photo_order)[:MAX_PHOTOS]
    return []


def local_photo_order(path: Path) -> tuple[int, str]:
    """``CMP-NEG - Camisa negra - 002.jpg`` va por su numero aunque cambie la descripcion."""
    number = re.search(r"(\d+)\s*$", path.stem)
    return (int(number.group(1)) if number else 0, path.name)


def current_photos(group: str, images_root: Path = IMAGES_ROOT) -> list[Path]:
    """Fotos ya preparadas para un grupo (``imagenes_firupost/CMP-BLA/foto_1.jpg``)."""
    folder = images_root / group
    if not folder.is_dir():
        return []
    photos = [path for path in folder.glob("foto_*") if path.suffix.lower() in LOCAL_IMAGE_EXTENSIONS]
    return sorted(photos, key=lambda path: int(re.sub(r"\D", "", path.stem) or 0))


class PhotoNumbers:
    """Numero fijo de cada foto dentro de su carpeta, reconocida por su contenido.

    Los anuncios programados y las fotos elegidas por cuenta guardan la ruta
    (``BOL-ROJ/foto_1.webp``). Numerarlas por su posicion en Drive hacia que una
    foto nueva corriera a las demas: el anuncio se quedaba sin foto o salia con
    otra (28 de diciembre). El numero de una foto retirada no se vuelve a usar.
    """

    def __init__(self, images_root: Path) -> None:
        self._root = images_root
        self.path = images_root / PHOTO_NUMBERS_NAME
        self._groups: dict[str, dict[str, str]] = {}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if isinstance(saved, dict):
            for group, names in saved.items():
                if isinstance(names, dict):
                    self._groups[str(group)] = {str(digest): str(name) for digest, name in names.items()}

    @staticmethod
    def _number(name: str) -> int:
        return int(re.sub(r"\D", "", Path(name).stem) or 0)

    def _known(self, group: str) -> dict[str, str]:
        known = self._groups.setdefault(group, {})
        # Las fotos que ya estan en la carpeta mandan: su ruta puede estar en uso.
        for path in current_photos(group, self._root):
            if path.name not in known.values():
                known.setdefault(_file_digest(path), path.name)
        return known

    def assign(self, group: str, sources: Iterable[Path]) -> list[tuple[Path, str]]:
        """Pares (foto, nombre) en el orden recibido, sin repetir contenido.

        Las primeras ``MAX_PHOTOS`` son las del anuncio; de las demas solo quedan
        las que ya tenian numero, por si un anuncio programado las usa.
        """
        known = self._known(group)
        last = max((self._number(name) for name in known.values()), default=0)
        assigned: list[tuple[Path, str]] = []
        seen: set[str] = set()
        for source in sources:
            digest = _file_digest(source)
            if digest in seen or (len(assigned) >= MAX_PHOTOS and digest not in known):
                continue
            seen.add(digest)
            if digest not in known:
                last += 1
                known[digest] = f"foto_{last}{source.suffix.lower()}"
            assigned.append((source, known[digest]))
        return assigned

    def save(self) -> None:
        _write_json_atomic(self.path, self._groups)


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json_atomic(path: Path, payload: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def run_sync(
    catalog: Iterable[CatalogItem],
    drive_groups: dict[str, list[DrivePhoto]],
    download: Callable[[DrivePhoto], Path | None],
    mapping: dict[str, str],
    *,
    categories: Callable[[str], str] | None = None,
    drive_offline: str = "",
    images_root: Path = IMAGES_ROOT,
    inventory_path: Path = INVENTORY_PATH,
    report_path: Path = REPORT_PATH,
    now: Callable[[], datetime] = datetime.now,
) -> dict[str, Any]:
    items = sorted(catalog, key=lambda item: item.code)
    report: dict[str, Any] = {
        "generated_at": now().isoformat(timespec="seconds"),
        "catalog_items": len(items),
        "publishable": [],
        "price_issues": [],
        "without_photos": [],
        "drive_photos": [],
        "local_photos": [],
        # Sin autorizacion de Drive se sigue con las fotos ya descargadas: el
        # inventario y los precios del SGI no dependen de Drive.
        "drive_offline": drive_offline,
    }
    rows: list[dict[str, Any]] = []
    staged: dict[str, list[str]] = {}
    size_folders: set[str] = set()
    images_root.mkdir(parents=True, exist_ok=True)
    staging = images_root / STAGING_NAME
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    numbers = PhotoNumbers(images_root)

    try:
        for item in items:
            group = product_group(item.code)
            if group != item.code:
                size_folders.add(item.code)
            if item.total_quantity <= 0:
                continue
            if item.price_issue or item.unit_price is None:
                issue = item.price_issue or "MISSING"
                report["price_issues"].append(
                    {"code": item.code, "issue": issue, "detail": PRICE_ISSUE_LABELS.get(issue, issue)}
                )
                continue

            old_code = mapping.get(item.code)
            if group in staged:
                # Otra talla del mismo color ya dejo sus fotos: se reutilizan.
                names = staged[group]
                origin = "drive_photos" if drive_groups.get(group) else "local_photos"
            else:
                sources: list[Path] = [
                    path for path in (download(photo) for photo in drive_groups.get(group, [])) if path
                ]
                origin = "drive_photos" if sources else ""
                if not sources and drive_offline:
                    # Sin Drive, la carpeta que dejo la ultima sincronizacion sigue valiendo.
                    sources = current_photos(group, images_root)
                    origin = "drive_photos" if sources else ""
                if not sources:
                    sources = local_photos(group, images_root, old_code)
                    origin = "local_photos" if sources else ""
                if not sources:
                    report["without_photos"].append({"code": item.code, "old_code": old_code})
                    continue
                folder = staging / group
                folder.mkdir()
                photos = numbers.assign(group, sources)
                for source, file_name in photos:
                    shutil.copy2(source, folder / file_name)
                names = [Path(file_name).stem for _source, file_name in photos[:MAX_PHOTOS]]
                staged[group] = names
            rows.append(
                {
                    "Titulo": listing_title(item),
                    "Precio": item.unit_price,
                    "Categoria": categories(item.code) if categories else "",
                    "Condicion": "Nuevo",
                    "Descripcion": item.description,
                    "Etiqueta": "",
                    "Sku": item.code,
                    "Ubicacion": DEFAULT_LOCATION,
                    "CarpetaImg": group,
                    "NombreImg": ";".join(names),
                }
            )
            report["publishable"].append(item.code)
            report[origin].append(item.code)

        # Primero los numeros: si se corta aqui, ninguna foto cambia de nombre.
        numbers.save()
        # Las carpetas de fotos se reemplazan una por una, ya completas: el
        # trabajador nunca encuentra una carpeta a medio copiar.
        for folder in sorted(staging.iterdir()):
            target = images_root / folder.name
            if target.exists():
                shutil.rmtree(target)
            folder.replace(target)
        # Las sincronizaciones anteriores guardaban una copia por talla
        # (CMP-BLA-L, CMP-BLA-M): ya no se usan. Las carpetas de codigos
        # anteriores al SGI (TSBK-M) no son tallas del catalogo y no se tocan.
        for code in sorted(size_folders - set(staged)):
            leftover = images_root / code
            if leftover.is_dir() and leftover.name != STAGING_NAME:
                shutil.rmtree(leftover)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    temporary_excel = inventory_path.with_name(inventory_path.stem + ".tmp.xlsx")
    pd.DataFrame(rows, columns=EXCEL_COLUMNS).to_excel(temporary_excel, index=False)
    os.replace(temporary_excel, inventory_path)
    _write_json_atomic(report_path, report)
    return report


def cached_drive_files(
    fetch: Callable[[], list[dict[str, Any]]],
    path: Path = DRIVE_INDEX_PATH,
    max_age_seconds: float = 3600,
    clock: Callable[[], float] = time.time,
) -> list[dict[str, Any]]:
    """Listar Drive entero es lento: el indice se reutiliza durante una hora."""
    if path.is_file() and clock() - path.stat().st_mtime < max_age_seconds:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cached, list):
                return cached
        except (OSError, ValueError):
            pass
    files = fetch()
    _write_json_atomic(path, files)
    return files


def revalidate_family(catalog: Iterable[CatalogItem], sku_prefixes: Iterable[str]) -> tuple[bool, str, str]:
    """Justo antes de publicar: ¿la familia sigue teniendo algo vendible en el SGI?"""
    prefixes = tuple(str(prefix).upper() for prefix in sku_prefixes if prefix)
    matching = [item for item in catalog if prefixes and item.code.startswith(prefixes)]
    publishable = [item for item in matching if item.publishable]
    if publishable:
        return True, "", f"{len(publishable)} variante(s) con stock y precio en el SGI."
    issues = [item for item in matching if item.total_quantity > 0 and item.price_issue]
    if issues:
        detail = PRICE_ISSUE_LABELS.get(str(issues[0].price_issue), str(issues[0].price_issue))
        return False, "PRICE_ISSUE", f"{detail}: {', '.join(item.code for item in issues[:5])}."
    return False, "OUT_OF_STOCK", "Sin stock en el SGI para este producto."


def revalidate_from_report(report: dict[str, Any], sku_prefixes: Iterable[str]) -> tuple[bool, str, str]:
    """Clasifica una familia con el reporte de la ultima sincronizacion.

    A diferencia de ``revalidate_family`` distingue un producto con stock pero sin
    foto de uno agotado: el primero pide trabajo a marketing, el segundo no.
    """
    prefixes = tuple(str(prefix).upper() for prefix in sku_prefixes if prefix)

    def matches(code: str) -> bool:
        return bool(prefixes) and str(code).upper().startswith(prefixes)

    publishable = [code for code in report.get("publishable", []) if matches(code)]
    if publishable:
        return True, "", f"{len(publishable)} variante(s) con stock, precio y foto."
    issues = [issue for issue in report.get("price_issues", []) if matches(issue.get("code", ""))]
    if issues:
        codes = ", ".join(issue["code"] for issue in issues[:5])
        return False, "PRICE_ISSUE", f"{issues[0].get('detail') or 'Precio dudoso en el SGI'}: {codes}."
    missing = [entry for entry in report.get("without_photos", []) if matches(entry.get("code", ""))]
    if missing:
        codes = ", ".join(photo_groups(entry["code"] for entry in missing)[:5])
        return False, "NO_PHOTOS", f"Con stock pero sin fotos en Drive ni locales: {codes}."
    return False, "OUT_OF_STOCK", "Sin stock en el SGI para este producto."


def sync_from_local_configuration(*, refresh_drive: bool = False, authorize_drive: bool = False) -> dict[str, Any]:
    from drive_photos import DEFAULT_EXCLUDED_FOLDERS, DriveLibrary, DriveNotAuthorized, group_photos, offline_download
    from marketplace_catalog import category_for_sku
    from sgi_client import SgiClient, load_settings

    settings = load_settings()
    drive_settings = settings.get("drive") or {}
    catalog = SgiClient.from_local_configuration().catalog()
    try:
        library = DriveLibrary.connect(interactive=authorize_drive)
    except DriveNotAuthorized as exc:
        if authorize_drive:
            raise
        # Drive solo trae fotos nuevas. Sin permiso se publica con lo ya
        # descargado en vez de frenar todo el bot (eso bloqueo 9 anuncios).
        return run_sync(
            catalog,
            group_photos(load_cached_drive_index()),
            offline_download(),
            load_mapping(),
            categories=category_for_sku,
            drive_offline=str(exc),
        )
    roots = [str(folder) for folder in drive_settings.get("root_folder_ids") or []]
    # Una lista vacia es una decision explicita: buscar tambien en esas carpetas.
    excluded = drive_settings.get("excluded_folder_names", list(DEFAULT_EXCLUDED_FOLDERS))
    max_age = 0 if refresh_drive else float((settings.get("sync") or {}).get("max_drive_index_age_minutes", 60)) * 60
    files = cached_drive_files(lambda: library.list_image_files(roots, excluded), max_age_seconds=max_age)
    return run_sync(catalog, group_photos(files), library.download, load_mapping(), categories=category_for_sku)


def load_cached_drive_index(path: Path = DRIVE_INDEX_PATH) -> list[dict[str, Any]]:
    """El ultimo listado de Drive, sin importar su antiguedad."""
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return cached if isinstance(cached, list) else []


def main() -> None:
    parser = argparse.ArgumentParser(description="Sincroniza el catalogo del SGI y las fotos de Drive con el bot.")
    parser.add_argument("--build-mapping", type=Path, help="Genera sgi_codigos_anteriores.json desde la plantilla de conteo.")
    parser.add_argument("--refresh-drive", action="store_true", help="Ignora el indice de Drive guardado.")
    parser.add_argument("--authorize-drive", action="store_true", help="Abre el navegador para autorizar Drive en solo lectura.")
    args = parser.parse_args()

    if args.build_mapping:
        mapping = build_mapping_from_workbook(args.build_mapping)
        _write_json_atomic(MAPPING_PATH, mapping)
        print(f"Equivalencias guardadas: {len(mapping)}")
        return

    report = sync_from_local_configuration(refresh_drive=args.refresh_drive, authorize_drive=args.authorize_drive)
    print(
        f"Catalogo del SGI: {report['catalog_items']} | publicables: {len(report['publishable'])} "
        f"(Drive {len(report['drive_photos'])}, locales {len(report['local_photos'])}) | "
        f"precio dudoso: {len(report['price_issues'])} | modelos sin foto: {len(photo_groups(entry['code'] for entry in report['without_photos']))}"
    )


if __name__ == "__main__":
    main()
