from __future__ import annotations

import calendar
import json
import shutil
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg2
import pytz
from decouple import config
from fastapi import HTTPException, UploadFile
from pony.orm import db_session, flush

from src.cuota_notas import (
    CUOTA_NOTAS_VALIDAS,
    NOTAS_PROYECCION,
    NOTAS_SIN_NUMERO,
    TIPO_DEFAULT,
    es_nota_proyeccion,
    es_nota_sin_vencimiento,
    es_venta_nueva,
    etiqueta_cuota_auto,
    etiqueta_dias_en_estado,
    etiqueta_nota_cuota,
    normalizar_nota_cuota,
)
from src.format_fechas import format_fecha_ar, label_actualizacion_caja
from src.discord_transcript_paths import resolve_transcript_filepath
from src.models import (
    CajaMeta,
    CajaVentaNueva,
    Cliente,
    Cuota,
    CuotaComprobante,
    DiscordTranscript,
    DocumentoLink,
    FathomBoard,
    MiroBoard,
    Observacion,
    Pago,
    ProximosPasos,
)
from src.pagos_cuotas import (
    ESTADOS_CON_SALDO,
    ESTADOS_CUOTA_PAGOS,
    absorber_cuota_en_destino,
    actualizar_imputacion,
    cuota_saldos_dict,
    eliminar_imputacion,
    historial_cliente,
    mover_imputacion_a_cuota,
    mover_saldo_a_cuota,
    pago_to_dict,
    recalcular_cuotas_cliente,
    registrar_pago,
    revertir_transferencias_salientes,
    saldo_pendiente,
    transferido_saliente,
)
from src.plan_venta import build_plan_cuotas, parse_mensaje_venta
from src.schemas import (
    ClienteCreate,
    ClientePatch,
    CuotaCreate,
    CuotaPatch,
    DocumentoLinkCreate,
    DocumentoLinkPatch,
    FathomBoardCreate,
    FathomBoardPatch,
    MiroBoardCreate,
    MiroBoardPatch,
    ObservacionCreate,
    ProximosPasosCreate,
    ProximosPasosPatch,
)

MANUAL_ESTADOS = frozenset({"pausa", "no_va_a_renovar", "estan_bien", "llamada_recompra", "inactivo"})
ESTADOS_VALIDOS = frozenset(
    {
        "vigente",
        "proximo_a_vencer",
        "vencido",
        "pausa",
        "no_va_a_renovar",
        "llamada_recompra",
        "estan_bien",
        "inactivo",
    }
)
OPORTUNIDADES_VALIDAS = frozenset(
    {"upsell_mid", "upsell_high", "upsell_boost", "upsell_advantage", "recompra", "consultar"}
)
# Caja 3: sistemas que compra gente de afuera (todo lo que pagan cae en Caja 3).
PLANES_SISTEMA = frozenset({"juan_ai_mensual", "juan_ai_anual", "leverage_mensual", "leverage_anual"})
PLANES_VALIDOS = frozenset({"entry", "mid", "high", "mentoria", "boost", "advantage", "2k", "dfy"}) | PLANES_SISTEMA
PLAN_ORDEN = {
    "dfy": 0, "high": 1, "mid": 2, "entry": 3, "boost": 4, "advantage": 5, "mentoria": 6, "2k": 7,
    "leverage_anual": 8, "leverage_mensual": 9, "juan_ai_anual": 10, "juan_ai_mensual": 11,
}
DURACION_POR_PLAN = {
    "entry": 120,
    "mid": 120,
    "high": 180,
    "boost": 240,
    "mentoria": 120,
    "advantage": 120,
    "2k": 90,  # backend offer: 3 meses
    "dfy": 180,  # DFY (04-11-2026): 6 meses por defecto hasta que se defina
    "juan_ai_mensual": 30,
    "juan_ai_anual": 365,
    "leverage_mensual": 30,
    "leverage_anual": 365,
}
PRIORIDADES_VALIDAS = frozenset({"alta", "media", "baja"})
RESPONSABLES_VALIDOS = frozenset({"lucas", "juampi", "juan", "ale"})
RESPONSABLE_LABELS = {
    "lucas": "Lucas",
    "juampi": "Juampi",
    "juan": "Juan",
    "ale": "Ale",
}
PRIORIDAD_ORDEN = {"alta": 0, "media": 1, "baja": 2, None: 3}
PRIORIDAD_DASHBOARD_ORDEN = {"p1": 0, "p2": 1, "p3": 2, "p4": 3}
MESES_ES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)
ESTADOS_CUOTA_VALIDOS = ESTADOS_CUOTA_PAGOS
UPLOAD_DIR = Path(config("UPLOAD_DIR", default="uploads"))
MAX_DISCORD_TXT_BYTES = 5 * 1024 * 1024
MAX_COMPROBANTE_BYTES = 8 * 1024 * 1024
COMPROBANTE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
COMPROBANTE_MEDIA = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _upload_root() -> Path:
    root = UPLOAD_DIR.expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    return root.resolve()


def _comprobantes_root() -> Path:
    return (_upload_root() / "comprobantes").resolve()


def _today() -> date:
    """Hoy en Argentina (UTC-3). El server suele correr en UTC."""
    return datetime.now(pytz.timezone("America/Argentina/Buenos_Aires")).date()


def _add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def normalizar_canal(canal: str | None) -> str | None:
    """'#Ema-Romero ' → 'ema-romero'. Vacío → None."""
    if not canal:
        return None
    limpio = canal.strip().lstrip("#").strip().lower()
    return limpio or None


def clave_classroom(canal: str | None) -> str | None:
    """La contraseña del Classroom es el canal con puntos: #ema-romero → ema.romero."""
    limpio = normalizar_canal(canal)
    return limpio.replace("-", ".") if limpio else None


def calcular_estado_efectivo(cliente: Cliente) -> str:
    if cliente.estado_cliente in MANUAL_ESTADOS:
        return cliente.estado_cliente

    if not cliente.fecha_vencimiento:
        return cliente.estado_cliente or "vigente"

    hoy = _today()
    if cliente.fecha_vencimiento < hoy:
        return "vencido"
    if cliente.fecha_vencimiento <= hoy + timedelta(days=30):
        return "proximo_a_vencer"
    return "vigente"


def calcular_dias_restantes(cliente: Cliente) -> int | None:
    if not cliente.fecha_vencimiento:
        return None
    return (cliente.fecha_vencimiento - _today()).days


def _decimal(value: Decimal | None) -> Decimal:
    return value if value is not None else Decimal("0")


def _marcar_cambio_caja() -> None:
    ahora = datetime.utcnow()
    row = CajaMeta.get(id=1)
    if row:
        row.cuotas_updated_at = ahora
        return
    CajaMeta(id=1, cuotas_updated_at=ahora)


def _ultima_actualizacion_caja() -> datetime | None:
    row = CajaMeta.get(id=1)
    if row and row.cuotas_updated_at:
        return row.cuotas_updated_at
    fechas = [c.created_at for c in Cuota.select() if c.created_at]
    fechas.extend(c.created_at for c in CuotaComprobante.select() if c.created_at)
    return max(fechas) if fechas else None


def _limpiar_imputaciones_cuota(cuota: Cuota) -> None:
    """Quita pagos imputados a la cuota (para poder volver a pendiente/vencida)."""
    imputaciones = list(cuota.imputaciones)
    pagos_tocados = []
    for item in imputaciones:
        pago = item.pago
        if pago:
            pagos_tocados.append(pago)
        item.delete()
    for pago in pagos_tocados:
        if pago and not list(pago.imputaciones):
            pago.delete()
    cuota.fecha_pago = None


def _recalcular_totales_cliente(cliente: Cliente) -> None:
    hoy = _today()
    recalcular_cuotas_cliente(cliente, hoy)
    pagado = Decimal("0")
    adeudado = Decimal("0")
    for cuota in cliente.cuotas:
        saldos = cuota_saldos_dict(cuota)
        pagado += saldos["monto_pagado_usd"]
        adeudado += saldos["saldo_pendiente_usd"]
    cliente.total_pagado_usd = pagado
    cliente.total_adeudado_usd = adeudado
    cliente.updated_at = datetime.utcnow()
    _marcar_cambio_caja()


def _get_cuota_cliente(cliente_id: int, cuota_id: int) -> tuple[Cliente, Cuota] | tuple[None, None]:
    cliente = Cliente.get(id=cliente_id)
    if not cliente:
        return None, None
    cuota = Cuota.get(id=cuota_id, cliente=cliente)
    if not cuota:
        return None, None
    return cliente, cuota


def _normalize_board_titulo(titulo: str) -> str:
    return titulo.strip().upper()


def _normalize_miro_titulo(titulo: str) -> str:
    return _normalize_board_titulo(titulo)


def _miro_board_to_dict(board: MiroBoard) -> dict:
    return {
        "id": board.id,
        "cliente_id": board.cliente.id,
        "titulo": board.titulo,
        "url": board.url,
        "created_at": board.created_at,
    }


def _fathom_board_to_dict(board: FathomBoard) -> dict:
    return {
        "id": board.id,
        "cliente_id": board.cliente.id,
        "titulo": board.titulo,
        "url": board.url,
        "created_at": board.created_at,
    }


def _discord_transcript_to_dict(transcript: DiscordTranscript) -> dict:
    return {
        "id": transcript.id,
        "cliente_id": transcript.cliente.id if transcript.cliente else None,
        "canal": transcript.canal,
        "categoria": transcript.categoria,
        "fecha": transcript.fecha,
        "filepath": transcript.filepath,
        "mensajes": transcript.mensajes or 0,
        "creado_en": transcript.creado_en,
    }


def _discord_transcript_agent_list_dict(transcript: DiscordTranscript) -> dict:
    return {
        "id": transcript.id,
        "canal": transcript.canal,
        "categoria": transcript.categoria,
        "fecha": transcript.fecha,
        "mensajes": transcript.mensajes or 0,
    }


def _sanitize_cliente_for_agent(data: dict) -> dict:
    result = dict(data)
    result["discord_transcripts"] = [
        {k: v for k, v in transcript.items() if k != "filepath"}
        for transcript in data.get("discord_transcripts", [])
    ]
    return result


def _documento_link_to_dict(link: DocumentoLink) -> dict:
    return {
        "id": link.id,
        "cliente_id": link.cliente.id,
        "titulo": link.titulo,
        "url": link.url,
        "created_at": link.created_at,
    }


def _discord_client_dir(cliente_id: int) -> Path:
    return _upload_root() / "discord" / str(cliente_id)


def _comprobantes_dir(cliente_id: int) -> Path:
    return _upload_root() / "comprobantes" / str(cliente_id)


def _migrar_arbol_uploads(kind: str, origen_id: int, destino_id: int) -> dict[str, str]:
    """Mueve archivos de uploads/{kind}/{origen} → {destino}. Devuelve old→new path strings."""
    src = _upload_root() / kind / str(origen_id)
    dst = _upload_root() / kind / str(destino_id)
    mapping: dict[str, str] = {}
    if not src.exists():
        return mapping

    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target = target.parent / f"{target.stem}-{uuid.uuid4().hex[:8]}{target.suffix}"
        shutil.move(str(item), str(target))

        old_rel = str(Path(kind) / str(origen_id) / rel).replace("\\", "/")
        new_rel = str(Path(kind) / str(destino_id) / target.relative_to(dst)).replace("\\", "/")
        mapping[old_rel] = new_rel
        mapping[str(item)] = str(target)
        try:
            mapping[str(item.resolve())] = str(target.resolve())
        except OSError:
            pass

    shutil.rmtree(src, ignore_errors=True)
    return mapping


def _remap_stored_path(
    stored: str | None,
    mapping: dict[str, str],
    origen_id: int,
    destino_id: int,
    kind: str,
) -> str | None:
    if not stored:
        return stored
    normalized = stored.replace("\\", "/")
    if normalized in mapping:
        return mapping[normalized]
    if stored in mapping:
        return mapping[stored]

    try:
        resolved = Path(stored).resolve()
        key = str(resolved)
        if key in mapping:
            mapped = mapping[key]
            if kind == "comprobantes" and f"/{kind}/" in mapped.replace("\\", "/"):
                parts = Path(mapped).parts
                if kind in parts:
                    idx = parts.index(kind)
                    return str(Path(*parts[idx:])).replace("\\", "/")
            return mapped
    except OSError:
        pass

    old_seg = f"{kind}/{origen_id}/"
    new_seg = f"{kind}/{destino_id}/"
    if old_seg in normalized:
        return normalized.replace(old_seg, new_seg)
    return stored


def _comprobante_ext(filename: str, content_type: str | None) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext in COMPROBANTE_EXTS:
        return ".jpg" if ext == ".jpeg" else ext
    mime = (content_type or "").split(";")[0].strip().lower()
    for candidate, media in COMPROBANTE_MEDIA.items():
        if media == mime:
            return ".jpg" if candidate == ".jpeg" else candidate
    raise HTTPException(status_code=400, detail="El comprobante debe ser JPG, PNG, WEBP o GIF.")


def _resolve_comprobante_path(stored: str | None) -> Path | None:
    """Resuelve paths relativos, absolutos locales y legacy /app/uploads/..."""
    if not stored:
        return None

    root = _upload_root()
    comps_root = _comprobantes_root()
    raw = Path(stored)
    candidates: list[Path] = []

    if raw.is_absolute():
        candidates.append(raw)
        parts = raw.parts
        if "uploads" in parts:
            idx = parts.index("uploads")
            candidates.append(root.joinpath(*parts[idx + 1 :]))
        if "comprobantes" in parts:
            idx = parts.index("comprobantes")
            candidates.append(comps_root.joinpath(*parts[idx + 1 :]))
    else:
        candidates.append(root / raw)
        candidates.append(Path.cwd() / raw)

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        try:
            resolved = cand.resolve()
            resolved.relative_to(comps_root)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            return resolved
    return None


def _unlink_comprobante(stored: str | None) -> None:
    path = _resolve_comprobante_path(stored)
    if path:
        path.unlink(missing_ok=True)


def _observacion_to_dict(observacion: Observacion) -> dict:
    return {
        "id": observacion.id,
        "cliente_id": observacion.cliente.id,
        "autor": observacion.autor,
        "texto": observacion.texto,
        "created_at": observacion.created_at,
    }


def _proximos_pasos_to_dict(paso: ProximosPasos) -> dict:
    return {
        "id": paso.id,
        "cliente_id": paso.cliente.id,
        "fecha_llamada": paso.fecha_llamada,
        "mentor": paso.mentor,
        "contenido": paso.contenido,
        "link": paso.link,
        "created_at": paso.created_at,
    }


def _sort_proximos_pasos(pasos: list[ProximosPasos]) -> list[ProximosPasos]:
    return sorted(
        pasos,
        key=lambda p: (p.fecha_llamada, p.created_at or datetime.min),
        reverse=True,
    )


@dataclass
class _ClienteRelationsCache:
    miros: dict[int, list[MiroBoard]] = field(default_factory=lambda: defaultdict(list))
    fathoms: dict[int, list[FathomBoard]] = field(default_factory=lambda: defaultdict(list))
    proximos_pasos: dict[int, list[ProximosPasos]] = field(default_factory=lambda: defaultdict(list))
    cuotas: dict[int, list[Cuota]] = field(default_factory=lambda: defaultdict(list))
    observaciones: dict[int, list[Observacion]] = field(default_factory=lambda: defaultdict(list))
    discord_transcripts: dict[int, list[DiscordTranscript]] = field(default_factory=lambda: defaultdict(list))
    documento_links: dict[int, list[DocumentoLink]] = field(default_factory=lambda: defaultdict(list))


def _load_relations_cache(*, include_detail: bool = False) -> _ClienteRelationsCache:
    cache = _ClienteRelationsCache()
    for board in MiroBoard.select():
        cache.miros[board.cliente.id].append(board)
    for board in FathomBoard.select():
        cache.fathoms[board.cliente.id].append(board)
    for paso in ProximosPasos.select():
        cache.proximos_pasos[paso.cliente.id].append(paso)
    for cuota in Cuota.select():
        cache.cuotas[cuota.cliente.id].append(cuota)
    if include_detail:
        for observacion in Observacion.select():
            cache.observaciones[observacion.cliente.id].append(observacion)
        for transcript in DiscordTranscript.select():
            if transcript.cliente:
                cache.discord_transcripts[transcript.cliente.id].append(transcript)
        for link in DocumentoLink.select():
            cache.documento_links[link.cliente.id].append(link)
    return cache


def _sorted_miro_boards(cliente: Cliente, cache: _ClienteRelationsCache | None = None) -> list[MiroBoard]:
    boards = cache.miros.get(cliente.id, []) if cache else list(cliente.miro_boards)
    return sorted(boards, key=lambda m: m.created_at or datetime.min)


def _sorted_fathom_boards(cliente: Cliente, cache: _ClienteRelationsCache | None = None) -> list[FathomBoard]:
    boards = cache.fathoms.get(cliente.id, []) if cache else list(cliente.fathom_boards)
    return sorted(boards, key=lambda b: b.created_at or datetime.min)


def _fathom_fields(
    cliente: Cliente,
    boards: list[FathomBoard],
) -> tuple[str | None, date | None, str | None]:
    if not boards:
        legacy = cliente.fathoms_url
        return legacy, None, legacy
    sorted_asc = sorted(boards, key=lambda b: b.created_at or datetime.min)
    sorted_desc = sorted(boards, key=lambda b: b.created_at or datetime.min, reverse=True)
    latest = sorted_desc[0]
    last_call = latest.created_at.date() if latest.created_at else None
    return sorted_asc[0].url, last_call, latest.url


def _normalize_email_list(values: list | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values or []:
        email = str(raw or "").strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)
        result.append(email)
    return result


def _emails_from_cliente(cliente: Cliente) -> list[str]:
    stored: list[str] = []
    raw = getattr(cliente, "emails_json", None)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                stored = [str(item) for item in parsed]
        except (TypeError, ValueError, json.JSONDecodeError):
            stored = []
    emails = _normalize_email_list([*stored, getattr(cliente, "email", None)])
    if not emails and cliente.email:
        emails = _normalize_email_list([cliente.email])
    return emails


def _apply_emails_to_cliente(cliente: Cliente, emails: list[str]) -> None:
    normalized = _normalize_email_list(emails)
    if not normalized:
        raise HTTPException(status_code=400, detail="Indicá al menos un email.")
    cliente.email = normalized[0]
    cliente.emails_json = json.dumps(normalized, ensure_ascii=False)


def _resolve_emails_payload(
    *,
    email: str | None = None,
    emails: list | None = None,
    current: list[str] | None = None,
) -> list[str]:
    if emails is not None:
        return _normalize_email_list(emails)
    if email is not None:
        base = list(current or [])
        primary = str(email).strip().lower()
        if not primary:
            return _normalize_email_list(base)
        rest = [item for item in base if item != primary]
        return _normalize_email_list([primary, *rest])
    return _normalize_email_list(current or [])


def _comprobante_to_dict(item: CuotaComprobante) -> dict:
    return {
        "id": item.id,
        "nombre": item.nombre,
        "pago_id": item.pago.id if getattr(item, "pago", None) is not None else None,
        "created_at": item.created_at,
    }


def _sorted_comprobantes(cuota: Cuota) -> list[CuotaComprobante]:
    return sorted(cuota.comprobantes, key=lambda c: (c.created_at or datetime.min, c.id))


def _comprobantes_de_pago(cuota: Cuota, pago_id: int, pagos_orden: list) -> list[dict]:
    comps = _sorted_comprobantes(cuota)
    linked = [_comprobante_to_dict(c) for c in comps if c.pago and c.pago.id == pago_id]
    if linked:
        return linked

    pago = next((p.pago for p in pagos_orden if p.pago and p.pago.id == pago_id), None)
    unlinked = [c for c in comps if getattr(c, "pago", None) is None]
    if unlinked and pago and pago.fecha:
        por_fecha = [
            c for c in unlinked
            if c.created_at and c.created_at.date() == pago.fecha
        ]
        if len(por_fecha) == 1:
            return [_comprobante_to_dict(por_fecha[0])]

    # Fallback: repartir comprobantes sin pago_id 1 a 1 entre pagos sin comprobante propio.
    if unlinked:
        pagos_sin_comp = [
            p.pago.id
            for p in pagos_orden
            if p.pago and not any(c.pago and c.pago.id == p.pago.id for c in comps)
        ]
        try:
            idx = pagos_sin_comp.index(pago_id)
        except ValueError:
            return []
        if idx < len(unlinked):
            return [_comprobante_to_dict(unlinked[idx])]
    return []


def _cuota_to_dict(cuota: Cuota, cuotas_cliente: list[Cuota] | None = None) -> dict:
    nota = normalizar_nota_cuota(cuota.notas)
    tipo = nota or TIPO_DEFAULT
    cuotas_ref = cuotas_cliente if cuotas_cliente is not None else list(cuota.cliente.cuotas)
    saldos = cuota_saldos_dict(cuota)
    pagos = sorted(
        list(cuota.imputaciones),
        key=lambda i: ((i.pago.fecha if i.pago else date.min), i.id or 0),
    )
    sugiere_mover = (
        not es_nota_sin_vencimiento(cuota.notas)
        and (
            saldos["saldo_pendiente_usd"] > 0
            or saldos["monto_pagado_usd"] > 0
        )
        and cuota.estado in ("pendiente", "parcialmente_pagada", "vencido", "pagado")
    )
    return {
        "id": cuota.id,
        "cliente_id": cuota.cliente.id,
        "monto_usd": saldos["monto_plan_usd"],
        "monto_plan_usd": saldos["monto_plan_usd"],
        "arrastre_usd": saldos["arrastre_usd"],
        "transferido_usd": saldos["transferido_usd"],
        "monto_exigido_usd": saldos["monto_exigido_usd"],
        "monto_pagado_usd": saldos["monto_pagado_usd"],
        "saldo_pendiente_usd": saldos["saldo_pendiente_usd"],
        "fecha_vence": cuota.fecha_vence,
        "fecha_pago": cuota.fecha_pago,
        "estado": cuota.estado,
        "tipo": tipo,
        "numero_cuota": getattr(cuota, "numero_cuota", None),
        "notas": tipo,
        "nota_label": etiqueta_cuota_auto(cuota, cuotas_ref),
        "sugiere_mover": sugiere_mover,
        "comprobantes": [_comprobante_to_dict(c) for c in _sorted_comprobantes(cuota)],
        "pagos": [
            {
                "id": item.id,
                "pago_id": item.pago.id if item.pago else 0,
                "monto_usd": _decimal(item.monto_usd),
                "fecha": item.pago.fecha if item.pago else None,
                "comprobantes": _comprobantes_de_pago(cuota, item.pago.id, pagos) if item.pago else [],
            }
            for item in pagos
        ],
        "created_at": cuota.created_at,
    }


def _solo_sena(cliente: Cliente, cuotas: list[Cuota]) -> bool:
    """Dejó la seña y nada más: sin canal todavía y la seña es lo único pagado. No cuenta como vigente."""
    if cliente.canal_discord:
        return False
    pagadas = [c for c in cuotas if c.estado == "pagado"]
    return bool(pagadas) and all(c.notas == "sena" for c in pagadas)


def _cliente_base_dict(
    cliente: Cliente,
    cache: _ClienteRelationsCache | None = None,
) -> dict:
    miros = _sorted_miro_boards(cliente, cache)
    fathom_boards = cache.fathoms.get(cliente.id, []) if cache else list(cliente.fathom_boards)
    pasos_raw = cache.proximos_pasos.get(cliente.id, []) if cache else list(cliente.proximos_pasos)
    pasos = _sort_proximos_pasos(pasos_raw)
    fathoms_url, fathom_last_call, fathom_last_call_url = _fathom_fields(cliente, fathom_boards)

    return {
        "id": cliente.id,
        "nombre": cliente.nombre,
        "email": cliente.email,
        "emails": _emails_from_cliente(cliente),
        "canal_discord": cliente.canal_discord,
        "clave_classroom": clave_classroom(cliente.canal_discord),
        "plan_actual": cliente.plan_actual,
        "fecha_inicio": cliente.fecha_inicio,
        "fecha_vencimiento": cliente.fecha_vencimiento,
        "estado_cliente": cliente.estado_cliente,
        "estado_efectivo": calcular_estado_efectivo(cliente),
        "dias_restantes": calcular_dias_restantes(cliente),
        "oportunidad": cliente.oportunidad,
        "responsable": cliente.responsable,
        "prioridad_cobro": cliente.prioridad_cobro,
        "total_pagado_usd": _decimal(cliente.total_pagado_usd),
        "total_adeudado_usd": _decimal(cliente.total_adeudado_usd),
        "miro_url": miros[0].url if miros else cliente.miro_url,
        "fathoms_url": fathoms_url,
        "fathom_last_call": fathom_last_call,
        "fathom_last_call_url": fathom_last_call_url,
        "miros": [_miro_board_to_dict(m) for m in miros],
        "ultimo_proximos_pasos": _proximos_pasos_to_dict(pasos[0]) if pasos else None,
        "fecha_alta": cliente.fecha_alta,
        "solo_sena": _solo_sena(cliente, cache.cuotas.get(cliente.id, []) if cache else list(cliente.cuotas)),
    }


def _proxima_cuota_pendiente(
    cliente: Cliente,
    cache: _ClienteRelationsCache | None = None,
) -> dict | None:
    cuotas = cache.cuotas.get(cliente.id, []) if cache else list(cliente.cuotas)
    pendientes = sorted(
        [c for c in cuotas if c.estado in ESTADOS_CON_SALDO and saldo_pendiente(c) > 0],
        key=lambda c: (c.fecha_vence or date.max, c.id),
    )
    if not pendientes:
        return None
    cuota = pendientes[0]
    nota = normalizar_nota_cuota(cuota.notas) or TIPO_DEFAULT
    saldos = cuota_saldos_dict(cuota)
    return {
        "id": cuota.id,
        "monto_usd": saldos["saldo_pendiente_usd"],
        "fecha_vence": cuota.fecha_vence,
        "estado": cuota.estado,
        "tipo": nota,
    }


def _orden_plan(plan: str) -> int:
    return PLAN_ORDEN.get(plan, 99)


def _sort_detalle_por_plan(items: list[dict]) -> None:
    items.sort(
        key=lambda x: (
            _orden_plan(x["plan_actual"]),
            -float(x["monto_usd"]),
            x["nombre"].lower(),
        ),
    )


def _sort_cuotas_a_cobrar(items: list[dict], ref: date) -> None:
    """Mes consultado primero; arrastre por mes (más reciente primero)."""
    ref_key = f"{ref.year:04d}-{ref.month:02d}"
    items.sort(
        key=lambda x: (
            *_orden_grupo_mes(x.get("grupo_key"), ref_key),
            _orden_plan(x["plan_actual"]),
            -float(x["monto_usd"]),
            x["nombre"].lower(),
        ),
    )


def _sort_proyeccion(items: list[dict], ref: date) -> None:
    """Por mes de vencimiento; posibilidad upsell al fondo (no suma al total)."""
    ref_key = f"{ref.year:04d}-{ref.month:02d}"
    items.sort(
        key=lambda x: (
            *_orden_grupo_mes(x.get("grupo_key"), ref_key),
            _orden_plan(x["plan_actual"]),
            -float(x["monto_usd"]),
            x["nombre"].lower(),
        ),
    )


def _mes_label(fecha: date) -> str:
    return f"{MESES_ES[fecha.month - 1]} {fecha.year}"


def _mes_grupo(fv: date | None, *, tipo: str | None = None) -> tuple[str, str]:
    """(grupo_key, etiqueta) para subdivisiones en listas del dashboard."""
    if tipo == "posibilidad_upsell":
        return ("zzzz-posibilidad", "Posibilidad upsell")
    if not fv:
        return ("0000-00", "Sin fecha")
    key = f"{fv.year:04d}-{fv.month:02d}"
    return (key, _mes_label(fv).capitalize())


def _orden_grupo_mes(grupo_key: str | None, ref_key: str) -> tuple:
    """Mes consultado → meses anteriores (más reciente primero) → posibilidad."""
    gk = grupo_key or "0000-00"
    if gk.startswith("zzzz"):
        return (2, 0)
    if gk == ref_key:
        return (0, 0)
    try:
        anio_s, mes_s = gk.split("-", 1)
        return (1, -(int(anio_s) * 12 + int(mes_s)))
    except ValueError:
        return (1, 0)


def _inicio_mes(fecha: date) -> date:
    return fecha.replace(day=1)


DIAS_SEMANA_ES = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
TIPOS_CAJA2 = frozenset({"cuota_upsell", "cuota_recompra", "posibilidad_upsell"})


def _es_caja_2(tipo: str) -> bool:
    return tipo in TIPOS_CAJA2


def _es_caja_3(tipo: str, plan: str | None) -> bool:
    """Sistemas/adicionales: cuota marcada como sistema o cliente con plan de sistema."""
    return tipo == "cuota_sistema" or (plan or "") in PLANES_SISTEMA


def _fin_de_mes(dia: date) -> date:
    ultimo = calendar.monthrange(dia.year, dia.month)[1]
    return date(dia.year, dia.month, ultimo)


def _fecha_vencimiento_a_cobrar(cuota: Cuota) -> date | None:
    """Fecha para agrupar en 'cuotas a cobrar'.

    Cuota completa: fecha_vence de la cuota.
    Saldo restante (subcuota): fin de mes del último pago — no hereda el vence original.
    """
    saldos = cuota_saldos_dict(cuota)
    if saldos["monto_pagado_usd"] > 0 and saldos["saldo_pendiente_usd"] > 0:
        fechas = [
            imp.pago.fecha
            for imp in list(cuota.imputaciones)
            if imp.pago is not None and imp.pago.fecha is not None
        ]
        if fechas:
            return _fin_de_mes(max(fechas))
    return cuota.fecha_vence


def _cuota_pendiente_del_mes(cuota: Cuota, ref: date) -> bool:
    """Cuotas del mes + barrido de vencidas de meses anteriores (sigue pendiente)."""
    if cuota.estado not in ESTADOS_CON_SALDO:
        return False
    if saldo_pendiente(cuota) <= 0:
        return False
    # Posibilidad de upsell: oportunidad abierta, visible en cualquier mes hasta cerrar/pagar.
    if es_nota_sin_vencimiento(cuota.notas):
        return True
    fv = _fecha_vencimiento_a_cobrar(cuota)
    if not fv:
        return False
    if fv.year == ref.year and fv.month == ref.month:
        return True
    # Barrido: vencida antes del mes consultado y aún impaga.
    return fv < date(ref.year, ref.month, 1)


def _fecha_cobro(cuota: Cuota, *, solo_fecha_pago: bool) -> date | None:
    if cuota.estado != "pagado":
        return None
    if solo_fecha_pago:
        return cuota.fecha_pago
    return cuota.fecha_pago or cuota.fecha_vence


def _sumar_cobrado_cajas(
    cuotas: list[Cuota],
    fecha: date,
    *,
    solo_fecha_pago: bool = False,
) -> tuple[Decimal, Decimal, Decimal]:
    caja_1 = Decimal("0")
    caja_2 = Decimal("0")
    caja_3 = Decimal("0")
    for cuota in cuotas:
        tipo = normalizar_nota_cuota(cuota.notas) or TIPO_DEFAULT
        plan = cuota.cliente.plan_actual if cuota.cliente else None
        for imp in list(cuota.imputaciones):
            pago = imp.pago
            fp = pago.fecha if pago else None
            if solo_fecha_pago:
                if fp != fecha:
                    continue
            else:
                if (fp or cuota.fecha_vence) != fecha:
                    continue
            monto = _decimal(imp.monto_usd)
            if _es_caja_3(tipo, plan):
                caja_3 += monto
            elif _es_caja_2(tipo):
                caja_2 += monto
            else:
                caja_1 += monto
    return caja_1, caja_2, caja_3


def _lunes_semana(fecha: date) -> date:
    return fecha - timedelta(days=fecha.weekday())


def _semana_vacia(lunes: date) -> dict[date, dict]:
    dias: dict[date, dict] = {}
    for i in range(7):
        dia = lunes + timedelta(days=i)
        dias[dia] = {
            "fecha": dia,
            "weekday": i,
            "label": DIAS_SEMANA_ES[i],
            "cobrado_usd": Decimal("0"),
            "caja1_usd": Decimal("0"),
            "caja2_usd": Decimal("0"),
            "caja3_usd": Decimal("0"),
        }
    return dias


def _cuotas_impagas(cuotas: list[Cuota]) -> list[Cuota]:
    return [c for c in cuotas if c.estado in ESTADOS_CON_SALDO and saldo_pendiente(c) > 0]


def _detalle_item(
    *,
    cliente_id: int,
    nombre: str,
    plan: str,
    monto: Decimal,
    subtitulo: str | None = None,
    estado: str | None = None,
    tipo: str | None = None,
    fecha: date | None = None,
    origen: str | None = None,
    grupo: str | None = None,
    grupo_key: str | None = None,
) -> dict:
    return {
        "cliente_id": cliente_id,
        "nombre": nombre,
        "plan_actual": plan,
        "monto_usd": monto,
        "subtitulo": subtitulo,
        "estado_efectivo": estado,
        "tipo": tipo,
        "fecha": fecha,
        "origen": origen,
        "grupo": grupo,
        "grupo_key": grupo_key,
    }


def _mes_offset(base: date, offset: int) -> date:
    """Primer día del mes `offset` meses antes de base (0 = mes actual)."""
    year, month = base.year, base.month - offset
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, 1)


ESTADO_LABELS = {
    "vigente": "Vigente",
    "proximo_a_vencer": "Próximo a vencer",
    "vencido": "Vencido",
    "pausa": "Pausa",
    "no_va_a_renovar": "No renueva",
    "llamada_recompra": "Llamada recompra",
    "estan_bien": "Están bien",
    "inactivo": "Inactivo",
}

OPORTUNIDAD_LABELS = {
    "upsell_mid": "Upsell → Mid Level",
    "upsell_high": "Upsell → High Level",
    "upsell_boost": "Upsell → Boost",
    "upsell_advantage": "Upsell → Advantage",
    "recompra": "Recompra de programa",
    "consultar": "Consultar oportunidad",
}


def _proyeccion_item(
    *,
    cliente_id: int,
    nombre: str,
    plan: str,
    monto: Decimal,
    subtitulo: str | None = None,
    responsable: str | None = None,
    tipo: str | None = None,
    grupo: str | None = None,
    grupo_key: str | None = None,
) -> dict:
    return {
        "cliente_id": cliente_id,
        "nombre": nombre,
        "plan_actual": plan,
        "monto_usd": monto,
        "subtitulo": subtitulo,
        "responsable": responsable,
        "tipo": tipo,
        "grupo": grupo,
        "grupo_key": grupo_key,
    }


def _caja_parte(cobrado: Decimal, pendiente: Decimal) -> dict:
    return {
        "cobrado_usd": cobrado,
        "pendiente_usd": pendiente,
        "total_usd": cobrado + pendiente,
    }


def _clasificar_accion_cobranza(
    *,
    cuotas: list[Cuota],
    base: dict,
    hoy: date,
) -> tuple[str, str, Cuota | None] | None:
    impagas = _cuotas_impagas(cuotas)
    inicio = _inicio_mes(hoy)

    antiguas = [c for c in impagas if c.fecha_vence and c.fecha_vence < inicio]
    if antiguas:
        cuota = min(antiguas, key=lambda c: c.fecha_vence)
        return "p1", f"Cuota de {_mes_label(cuota.fecha_vence)} sin pagar", cuota

    del_mes = [
        c for c in impagas
        if c.fecha_vence and c.fecha_vence.year == hoy.year and c.fecha_vence.month == hoy.month
    ]
    if del_mes:
        cuota = min(del_mes, key=lambda c: c.fecha_vence)
        dias = (cuota.fecha_vence - hoy).days
        if dias < 0:
            motivo = f"Cuota de {_mes_label(cuota.fecha_vence)} vencida"
        elif dias == 0:
            motivo = f"Cuota de {_mes_label(cuota.fecha_vence)} vence hoy"
        elif dias <= 7:
            motivo = f"Cuota vence en {dias} días"
        else:
            motivo = f"Cuota de {_mes_label(cuota.fecha_vence)} pendiente"
        return "p2", motivo, cuota

    if impagas:
        cuota = min(impagas, key=lambda c: c.fecha_vence or date.max)
        return "p2", "Cuota pendiente", cuota

    if base["estado_efectivo"] == "vencido":
        return "p3", "Programa vencido", None
    if base["estado_efectivo"] == "proximo_a_vencer":
        dias = base.get("dias_restantes")
        motivo = f"Programa vence en {dias} días" if dias is not None else "Programa próximo a vencer"
        return "p3", motivo, None

    if base.get("prioridad_cobro") == "alta" and base["total_adeudado_usd"] > 0:
        return "p4", "Prioridad manual alta", None

    return None


def _format_respuesta(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    return text if text else "—"


def _form_data_to_respuestas(form_data: dict) -> list[dict]:
    if not isinstance(form_data, dict):
        return []

    labels = {**LEGACY_FORM_LABELS, **FORM_QUESTION_LABELS}
    keys = sorted(form_data.keys(), key=lambda key: (not str(key).isdigit(), int(key) if str(key).isdigit() else str(key)))

    return [
        {
            "pregunta": labels.get(str(key), str(key)),
            "respuesta": _format_respuesta(form_data[key]),
        }
        for key in keys
    ]


def _fetch_onboarding_form(session_id: int) -> list[dict]:
    database_url = config("DATABASE_URL", default="")
    if not database_url or not session_id:
        return []

    conn = psycopg2.connect(database_url)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT form_data
                FROM onboarding.forms
                WHERE session_id::text = %s
                ORDER BY submitted_at DESC NULLS LAST
                LIMIT 1
                """,
                (str(session_id),),
            )
            row = cur.fetchone()
            if not row or not row[0]:
                return []
            form_data = row[0]
            if isinstance(form_data, str):
                form_data = json.loads(form_data)
            return _form_data_to_respuestas(form_data)
    except Exception:
        return []
    finally:
        conn.close()


class ClientesServices:
    def crear_cliente(self, data: ClienteCreate) -> dict:
        if data.plan_actual not in PLANES_VALIDOS:
            raise HTTPException(status_code=400, detail="Plan inválido.")

        if data.estado_cliente not in ESTADOS_VALIDOS:
            raise HTTPException(status_code=400, detail="Estado de cliente inválido.")

        fecha_inicio = data.fecha_inicio or _today()
        duracion_dias = data.duracion_dias or DURACION_POR_PLAN[data.plan_actual]
        fecha_vencimiento = data.fecha_vencimiento or (fecha_inicio + timedelta(days=duracion_dias))
        emails = _resolve_emails_payload(email=data.email, emails=data.emails)
        if not emails:
            raise HTTPException(status_code=400, detail="Indicá al menos un email.")

        with db_session:
            cliente_kwargs = {
                "nombre": data.nombre.strip(),
                "email": emails[0],
                "emails_json": json.dumps(emails, ensure_ascii=False),
                "plan_actual": data.plan_actual,
                "fecha_inicio": fecha_inicio,
                "duracion_dias": duracion_dias,
                "fecha_vencimiento": fecha_vencimiento,
                "estado_cliente": data.estado_cliente,
                "total_pagado_usd": data.total_pagado_usd,
                "total_adeudado_usd": data.total_adeudado_usd,
            }
            if data.session_id is not None:
                cliente_kwargs["session_id"] = data.session_id
            if data.observaciones is not None:
                cliente_kwargs["observaciones"] = data.observaciones

            cliente = Cliente(**cliente_kwargs)
            flush()
            return _cliente_base_dict(cliente)

    def listar_clientes(
        self,
        *,
        estado: str | None = None,
        plan: str | None = None,
        q: str | None = None,
        orden: str = "alta_desc",
    ) -> list[dict]:
        with db_session:
            clientes = []
            for cliente in Cliente.select():
                if plan and cliente.plan_actual != plan:
                    continue
                clientes.append(cliente)

            if q:
                needle = q.strip().lower()
                clientes = [
                    cliente
                    for cliente in clientes
                    if needle in cliente.nombre.lower()
                    or any(needle in email for email in _emails_from_cliente(cliente))
                ]

            cache = _load_relations_cache()
            items = [_cliente_base_dict(cliente, cache) for cliente in clientes]

        if estado:
            items = [item for item in items if item["estado_efectivo"] == estado]

        reverse = orden.endswith("_desc")

        if orden.startswith("venc"):
            def sort_key(item: dict) -> tuple:
                fv = item["fecha_vencimiento"]
                return (fv is None, fv or date.min)
        elif orden.startswith("nombre"):
            def sort_key(item: dict) -> tuple:
                return ((item.get("nombre") or "").casefold(), item["id"])
        else:
            def sort_key(item: dict) -> tuple:
                alta = item.get("fecha_alta")
                return (alta or datetime.min, item["id"])

        items.sort(key=sort_key, reverse=reverse)
        return items

    def listar_cobranza(self) -> list[dict]:
        with db_session:
            clientes = []
            for cliente in Cliente.select():
                clientes.append(cliente)

            cache = _load_relations_cache()
            items: list[dict] = []
            for cliente in clientes:
                base = _cliente_base_dict(cliente, cache)
                adeudado = base["total_adeudado_usd"]
                estado_efectivo = base["estado_efectivo"]
                if adeudado > 0 or estado_efectivo in {"vencido", "proximo_a_vencer"}:
                    item = {**base, "proxima_cuota": _proxima_cuota_pendiente(cliente, cache)}
                    items.append(item)

        items.sort(
            key=lambda item: (
                PRIORIDAD_ORDEN.get(item["prioridad_cobro"], 3),
                item["dias_restantes"] if item["dias_restantes"] is not None else 999999,
            )
        )
        return items

    @db_session
    def listar_ventas_nuevas(self, periodo: str) -> list[str]:
        filas = CajaVentaNueva.select_by_sql(
            "SELECT * FROM clients.caja_ventas_nuevas WHERE periodo = $periodo ORDER BY clave"
        )
        return [fila.clave for fila in filas]

    @db_session
    def marcar_venta_nueva(self, periodo: str, claves: list[str], nueva: bool) -> list[str]:
        for clave in claves:
            fila = CajaVentaNueva.get(periodo=periodo, clave=clave)
            if nueva and fila is None:
                CajaVentaNueva(periodo=periodo, clave=clave)
            elif not nueva and fila is not None:
                fila.delete()
        flush()
        return self.listar_ventas_nuevas(periodo)

    def obtener_dashboard(
        self,
        mes: int | None = None,
        anio: int | None = None,
        semana: date | None = None,
    ) -> dict:
        hoy = _today()
        if mes is not None and anio is not None:
            ref = date(anio, mes, 1)
        else:
            ref = _inicio_mes(hoy)

        lunes = _lunes_semana(semana or hoy)
        domingo = lunes + timedelta(days=6)
        dias_semana = _semana_vacia(lunes)

        detalles_cuotas: list[dict] = []
        detalles_proyeccion: list[dict] = []
        detalles_cobrado: list[dict] = []
        detalles_semana: list[dict] = []
        detalles_sistemas: list[dict] = []
        ultima_actualizacion: datetime | None = None
        meses_proyeccion: dict[tuple[int, int], dict] = {}
        for offset in range(6):
            punto = _add_months(ref, offset)
            meses_proyeccion[(punto.year, punto.month)] = {
                "mes": punto.month,
                "anio": punto.year,
                "mes_label": _mes_label(punto),
                "cuotas_usd": Decimal("0"),
                "upsell_usd": Decimal("0"),
                "recompra_usd": Decimal("0"),
                "sistemas_usd": Decimal("0"),
            }

        with db_session:
            clientes: list[Cliente] = []
            for cliente in Cliente.select():
                clientes.append(cliente)
            cache = _load_relations_cache()

            cuotas_a_cobrar = Decimal("0")
            proyeccion_total = Decimal("0")
            caja_2_cobrado_usd = Decimal("0")
            caja_2_cobrado_total_usd = Decimal("0")
            venta_cobrado = Decimal("0")
            venta_nueva_cobrado = Decimal("0")
            cuota_venta_cobrado = Decimal("0")
            upsell_cobrado = Decimal("0")
            recompra_cobrado = Decimal("0")
            venta_pendiente = Decimal("0")
            upsell_pendiente = Decimal("0")
            recompra_pendiente = Decimal("0")
            sistema_cobrado = Decimal("0")
            sistema_pendiente = Decimal("0")

            for cliente in clientes:
                recalcular_cuotas_cliente(cliente, hoy)
                base = _cliente_base_dict(cliente, cache)
                cuotas = cache.cuotas.get(cliente.id, []) or list(cliente.cuotas)
                estado = base["estado_efectivo"]

                # Cobrado = imputaciones de pagos (soporta parciales).
                for pago in list(cliente.pagos):
                    fp = pago.fecha
                    if not fp:
                        continue
                    for imp in list(pago.imputaciones):
                        cuota = imp.cuota
                        monto = _decimal(imp.monto_usd)
                        if monto <= 0:
                            continue
                        tipo = normalizar_nota_cuota(cuota.notas) or TIPO_DEFAULT
                        caja_2_cobrado_total_usd += monto
                        if lunes <= fp <= domingo:
                            dia_semana = dias_semana[fp]
                            dia_semana["cobrado_usd"] += monto
                            if _es_caja_3(tipo, base["plan_actual"]):
                                dia_semana["caja3_usd"] += monto
                                origen_semana = "sistema"
                            elif _es_caja_2(tipo):
                                dia_semana["caja2_usd"] += monto
                                origen_semana = "recompra" if tipo == "cuota_recompra" else "upsell"
                            elif es_venta_nueva(cuota, cuotas):
                                dia_semana["caja1_usd"] += monto
                                origen_semana = "venta_nueva"
                            else:
                                dia_semana["caja1_usd"] += monto
                                origen_semana = "cuota_venta"
                            detalles_semana.append(_detalle_item(
                                cliente_id=cliente.id,
                                nombre=base["nombre"],
                                plan=base["plan_actual"],
                                monto=monto,
                                subtitulo=f"{etiqueta_cuota_auto(cuota, cuotas)} · pagó {format_fecha_ar(fp)}",
                                estado=base["estado_efectivo"],
                                tipo=tipo,
                                fecha=fp,
                                origen=origen_semana,
                            ))
                        if fp.year == ref.year and fp.month == ref.month:
                            caja_2_cobrado_usd += monto
                            if _es_caja_3(tipo, base["plan_actual"]):
                                sistema_cobrado += monto
                                origen = "sistema"
                            elif tipo in {"cuota_upsell", "posibilidad_upsell"}:
                                upsell_cobrado += monto
                                origen = "upsell"
                            elif tipo == "cuota_recompra":
                                recompra_cobrado += monto
                                origen = "recompra"
                            elif es_venta_nueva(cuota, cuotas):
                                venta_cobrado += monto
                                venta_nueva_cobrado += monto
                                origen = "venta_nueva"
                            else:
                                venta_cobrado += monto
                                cuota_venta_cobrado += monto
                                origen = "cuota_venta"
                            detalles_cobrado.append(_detalle_item(
                                cliente_id=cliente.id,
                                nombre=base["nombre"],
                                plan=base["plan_actual"],
                                monto=monto,
                                subtitulo=f"{etiqueta_cuota_auto(cuota, cuotas)} · pagó {format_fecha_ar(fp)}",
                                estado=base["estado_efectivo"],
                                tipo=tipo,
                                fecha=fp,
                                origen=origen,
                            ))

                for cuota in cuotas:
                    tipo = normalizar_nota_cuota(cuota.notas) or TIPO_DEFAULT
                    fv = _fecha_vencimiento_a_cobrar(cuota)
                    monto = saldo_pendiente(cuota)

                    if cuota.estado not in ESTADOS_CON_SALDO or monto <= 0:
                        continue
                    # Inactivos: no suman cuotas pendientes ni proyección.
                    if estado == "inactivo":
                        continue
                    sin_vence = es_nota_sin_vencimiento(cuota.notas)
                    if not fv and not sin_vence:
                        continue
                    if sin_vence:
                        bucket = meses_proyeccion.get((ref.year, ref.month))
                    else:
                        bucket = meses_proyeccion.get((fv.year, fv.month)) if fv else None
                    es_sistema = _es_caja_3(tipo, base["plan_actual"])
                    if bucket is not None and tipo != "posibilidad_upsell":
                        if es_sistema:
                            bucket["sistemas_usd"] += monto
                        elif tipo == "cuota_upsell":
                            bucket["upsell_usd"] += monto
                        elif tipo == "cuota_recompra":
                            bucket["recompra_usd"] += monto
                        else:
                            bucket["cuotas_usd"] += monto

                    if not _cuota_pendiente_del_mes(cuota, ref):
                        continue
                    nota_label = etiqueta_cuota_auto(cuota, cuotas)

                    if es_sistema:
                        # Caja 3 va aparte: no suma a cuotas a cobrar ni a proyección.
                        sistema_pendiente += monto
                        fecha_txt = format_fecha_ar(fv) if fv else ""
                        detalles_sistemas.append(_detalle_item(
                            cliente_id=cliente.id,
                            nombre=base["nombre"],
                            plan=base["plan_actual"],
                            monto=monto,
                            subtitulo=f"{nota_label} · vence {fecha_txt}" if fecha_txt else nota_label,
                            estado=estado,
                            tipo=tipo,
                            fecha=fv,
                            origen="sistema",
                        ))
                        continue

                    if es_nota_proyeccion(cuota.notas):
                        # Posibilidad upsell: visible al fondo, no suma a proyecciones.
                        if tipo != "posibilidad_upsell":
                            proyeccion_total += monto
                            if tipo == "cuota_upsell":
                                upsell_pendiente += monto
                            else:
                                recompra_pendiente += monto
                        responsable = base.get("responsable")
                        responsable_label = RESPONSABLE_LABELS.get(responsable)
                        grupo_key, grupo = _mes_grupo(fv, tipo=tipo)
                        if sin_vence:
                            desde = (cuota.created_at.date() if cuota.created_at else None) or fv
                            subtitulo = f"{nota_label} · {etiqueta_dias_en_estado(desde, hoy)}"
                        else:
                            subtitulo = f"{nota_label} · {format_fecha_ar(fv)}"
                        if responsable_label:
                            subtitulo = f"{subtitulo} · {responsable_label}"
                        detalles_proyeccion.append(_proyeccion_item(
                            cliente_id=cliente.id,
                            nombre=base["nombre"],
                            plan=base["plan_actual"],
                            monto=monto,
                            subtitulo=subtitulo,
                            responsable=responsable,
                            tipo=tipo,
                            grupo=grupo,
                            grupo_key=grupo_key,
                        ))
                        continue

                    cuotas_a_cobrar += monto
                    venta_pendiente += monto
                    grupo_key, grupo = _mes_grupo(fv, tipo=tipo)
                    saldos = cuota_saldos_dict(cuota)
                    label = "Subcuota" if saldos["monto_pagado_usd"] > 0 else nota_label
                    fecha_txt = format_fecha_ar(fv) if fv else ""
                    subtitulo = f"{label} · {fecha_txt}" if fecha_txt else label
                    detalles_cuotas.append(_detalle_item(
                        cliente_id=cliente.id,
                        nombre=base["nombre"],
                        plan=base["plan_actual"],
                        monto=monto,
                        subtitulo=subtitulo,
                        estado=estado,
                        tipo=tipo,
                        fecha=fv,
                        grupo=grupo,
                        grupo_key=grupo_key,
                    ))

            ultima_actualizacion = _ultima_actualizacion_caja()

        _sort_cuotas_a_cobrar(detalles_cuotas, ref)
        _sort_proyeccion(detalles_proyeccion, ref)
        def cobrado_sort(item: dict) -> tuple:
            return (-((item.get("fecha") or date.min).toordinal()), item["nombre"].lower())

        detalles_cobrado.sort(key=cobrado_sort)
        detalles_semana.sort(key=cobrado_sort)
        detalles_sistemas.sort(key=lambda item: ((item.get("fecha") or date.max).toordinal(), item["nombre"].lower()))

        caja_1_usd: Decimal | None = None
        caja_2_usd = cuotas_a_cobrar + proyeccion_total
        total_mes_usd = (caja_1_usd or Decimal("0")) + caja_2_usd
        venta_parte = _caja_parte(venta_cobrado, venta_pendiente)
        upsell_parte = _caja_parte(upsell_cobrado, upsell_pendiente)
        recompra_parte = _caja_parte(recompra_cobrado, recompra_pendiente)
        sistemas_parte = _caja_parte(sistema_cobrado, sistema_pendiente)

        return {
            "resumen": {
                "mes_label": _mes_label(ref),
                "mes": ref.month,
                "anio": ref.year,
                "cuotas_a_cobrar_usd": cuotas_a_cobrar,
                "proyeccion_usd": proyeccion_total,
                "caja_1_usd": caja_1_usd,
                "caja_2_usd": caja_2_usd,
                "caja_2_cobrado_usd": caja_2_cobrado_usd,
                "caja_2_cobrado_total_usd": caja_2_cobrado_total_usd,
                "caja_3_pendiente_usd": sistema_pendiente,
                "total_mes_usd": total_mes_usd,
            },
            "detalles": {
                "cuotas": detalles_cuotas,
                "proyeccion": detalles_proyeccion,
                "cobrado": detalles_cobrado,
                "semana": detalles_semana,
                "sistemas_pendientes": detalles_sistemas,
            },
            "proyeccion_meses": list(meses_proyeccion.values()),
            "semana": {
                "inicio": lunes,
                "fin": domingo,
                "total_usd": sum((d["cobrado_usd"] for d in dias_semana.values()), Decimal("0")),
                "dias": list(dias_semana.values()),
            },
            "mes_cajas": {
                "venta": venta_parte,
                "upsell": upsell_parte,
                "recompra": recompra_parte,
                "sistemas": sistemas_parte,
                "caja_1_usd": venta_parte["total_usd"],
                "caja_2_usd": upsell_parte["total_usd"] + recompra_parte["total_usd"],
                "caja_3_usd": sistemas_parte["total_usd"],
                "venta_nueva_usd": venta_nueva_cobrado,
                "cuota_venta_usd": cuota_venta_cobrado,
            },
            "ultima_actualizacion": ultima_actualizacion,
            "ultima_actualizacion_label": label_actualizacion_caja(ultima_actualizacion),
        }

    def obtener_cobrado_semana(self, fecha: date) -> dict:
        dash = self.obtener_dashboard(semana=fecha)
        semana = dash["semana"]
        dias = list(semana["dias"])
        caja_1 = sum((d["caja1_usd"] for d in dias), Decimal("0"))
        caja_2 = sum((d["caja2_usd"] for d in dias), Decimal("0"))
        caja_3 = sum((d["caja3_usd"] for d in dias), Decimal("0"))
        return {
            "semana": {
                "desde": semana["inicio"],
                "hasta": semana["fin"],
            },
            "total": semana["total_usd"],
            "por_dia": [
                {
                    "fecha": d["fecha"],
                    "dia": d["label"],
                    "total": d["cobrado_usd"],
                    "caja_1": d["caja1_usd"],
                    "caja_2": d["caja2_usd"],
                    "caja_3": d["caja3_usd"],
                }
                for d in dias
            ],
            "totales": {
                "caja_1": caja_1,
                "caja_2": caja_2,
                "caja_3": caja_3,
            },
        }

    def obtener_cobrado_mes(self, mes: int, anio: int) -> dict:
        dash = self.obtener_dashboard(mes=mes, anio=anio)
        cajas = dash["mes_cajas"]
        caja_1 = cajas["venta"]["cobrado_usd"]
        caja_2 = cajas["upsell"]["cobrado_usd"] + cajas["recompra"]["cobrado_usd"]
        caja_3 = cajas["sistemas"]["cobrado_usd"]
        return {
            "mes": f"{anio:04d}-{mes:02d}",
            "total": caja_1 + caja_2 + caja_3,
            "caja_1": caja_1,
            "caja_2": caja_2,
            "caja_3": caja_3,
        }

    def obtener_plata_dia(self, fecha: date) -> dict:
        with db_session:
            caja_1, caja_2, caja_3 = _sumar_cobrado_cajas(
                list(Cuota.select()),
                fecha,
                solo_fecha_pago=True,
            )
        return {
            "fecha": fecha,
            "plata_del_dia": {
                "total": caja_1 + caja_2 + caja_3,
                "caja_1": caja_1,
                "caja_2": caja_2,
                "caja_3": caja_3,
            },
        }

    def obtener_cliente(self, cliente_id: int) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            recalcular_cuotas_cliente(cliente, _today())
            cache = _load_relations_cache(include_detail=True)
            cid = cliente.id
            cuotas = sorted(list(cliente.cuotas), key=lambda c: c.fecha_vence or date.max)
            observaciones = sorted(
                cache.observaciones.get(cid, []),
                key=lambda o: o.created_at or datetime.min,
                reverse=True,
            )
            miros = _sorted_miro_boards(cliente, cache)
            fathoms = _sorted_fathom_boards(cliente, cache)
            discord_transcripts = sorted(
                cache.discord_transcripts.get(cid, []),
                key=lambda t: t.creado_en or datetime.min,
                reverse=True,
            )
            documento_links = sorted(
                cache.documento_links.get(cid, []),
                key=lambda d: d.created_at or datetime.min,
            )
            proximos_pasos = _sort_proximos_pasos(cache.proximos_pasos.get(cid, []))
            data = {
                **_cliente_base_dict(cliente, cache),
                "session_id": cliente.session_id,
                "fecha_inicio": cliente.fecha_inicio,
                "duracion_dias": cliente.duracion_dias,
                "fecha_recompra": cliente.fecha_recompra,
                "arreglo_closer": cliente.arreglo_closer,
                "miros": [_miro_board_to_dict(m) for m in miros],
                "fathoms": [_fathom_board_to_dict(f) for f in fathoms],
                "discord_transcripts": [_discord_transcript_to_dict(t) for t in discord_transcripts],
                "documento_links": [_documento_link_to_dict(d) for d in documento_links],
                "observaciones": [_observacion_to_dict(o) for o in observaciones],
                "proximos_pasos": [_proximos_pasos_to_dict(p) for p in proximos_pasos],
                "fecha_alta": cliente.fecha_alta,
                "fecha_baja": cliente.fecha_baja,
                "updated_at": cliente.updated_at,
                "cuotas": [_cuota_to_dict(c, cuotas) for c in cuotas],
            }

        data["formulario_onboarding"] = (
            _fetch_onboarding_form(data["session_id"]) if data.get("session_id") else []
        )
        return data

    def actualizar_cliente(self, cliente_id: int, patch: ClientePatch) -> dict | None:
        payload = patch.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="No se enviaron campos para actualizar.")

        if "estado_cliente" in payload and payload["estado_cliente"] not in ESTADOS_VALIDOS:
            raise HTTPException(status_code=400, detail="Estado de cliente inválido.")

        if "plan_actual" in payload and payload["plan_actual"] not in PLANES_VALIDOS:
            raise HTTPException(status_code=400, detail="Plan inválido.")

        if "oportunidad" in payload and payload["oportunidad"] not in OPORTUNIDADES_VALIDAS:
            raise HTTPException(status_code=400, detail="Oportunidad inválida.")

        if "prioridad_cobro" in payload and payload["prioridad_cobro"] not in PRIORIDADES_VALIDAS:
            raise HTTPException(status_code=400, detail="Prioridad de cobro inválida.")

        if "responsable" in payload and payload["responsable"] is not None and payload["responsable"] not in RESPONSABLES_VALIDOS:
            raise HTTPException(status_code=400, detail="Responsable inválido.")

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            emails_in = payload.pop("emails", None) if "emails" in payload else None
            email_in = payload.pop("email", None) if "email" in payload else None
            if "canal_discord" in payload:
                payload["canal_discord"] = normalizar_canal(payload["canal_discord"])

            for field, value in payload.items():
                setattr(cliente, field, value)

            if emails_in is not None or email_in is not None:
                resolved = _resolve_emails_payload(
                    email=email_in,
                    emails=emails_in,
                    current=_emails_from_cliente(cliente),
                )
                _apply_emails_to_cliente(cliente, resolved)

            cliente.updated_at = datetime.utcnow()

            return _cliente_base_dict(cliente)

    def migrar_cliente(self, origen_id: int, destino_id: int) -> dict:
        """Copia datos del origen al destino (salvo nombre), reasigna relaciones y borra el origen."""
        if origen_id == destino_id:
            raise HTTPException(status_code=400, detail="Origen y destino deben ser clientes distintos.")

        with db_session:
            if not Cliente.get(id=origen_id):
                raise HTTPException(status_code=404, detail="Cliente origen no encontrado.")
            if not Cliente.get(id=destino_id):
                raise HTTPException(status_code=404, detail="Cliente destino no encontrado.")

        path_mapping: dict[str, str] = {}
        path_mapping.update(_migrar_arbol_uploads("comprobantes", origen_id, destino_id))
        path_mapping.update(_migrar_arbol_uploads("discord", origen_id, destino_id))

        with db_session:
            origen = Cliente.get(id=origen_id)
            destino = Cliente.get(id=destino_id)
            if not origen or not destino:
                raise HTTPException(status_code=404, detail="Cliente no encontrado.")

            for cuota in list(origen.cuotas):
                for comprobante in list(cuota.comprobantes):
                    comprobante.filepath = _remap_stored_path(
                        comprobante.filepath,
                        path_mapping,
                        origen_id,
                        destino_id,
                        "comprobantes",
                    ) or comprobante.filepath
                cuota.cliente = destino

            for obs in list(origen.registros_observacion):
                obs.cliente = destino
            for board in list(origen.miro_boards):
                board.cliente = destino
            for board in list(origen.fathom_boards):
                board.cliente = destino
            for link in list(origen.documento_links):
                link.cliente = destino
            for paso in list(origen.proximos_pasos):
                paso.cliente = destino

            destino_keys = {(t.canal, t.fecha) for t in destino.discord_transcripts}
            for transcript in list(origen.discord_transcripts):
                if (transcript.canal, transcript.fecha) in destino_keys:
                    # El destino ya tiene ese canal/fecha (p.ej. sync Discord): se descarta el del origen.
                    transcript.delete()
                    continue
                transcript.filepath = _remap_stored_path(
                    transcript.filepath,
                    path_mapping,
                    origen_id,
                    destino_id,
                    "discord",
                ) or transcript.filepath
                transcript.cliente = destino

            # Conservar nombre (y fecha_alta) del destino; el resto viene del origen.
            destino.email = origen.email
            destino.emails_json = getattr(origen, "emails_json", None)
            destino.plan_actual = origen.plan_actual
            if origen.session_id is not None:
                destino.session_id = origen.session_id
            destino.fecha_inicio = origen.fecha_inicio
            destino.duracion_dias = origen.duracion_dias
            destino.fecha_vencimiento = origen.fecha_vencimiento
            destino.fecha_recompra = origen.fecha_recompra
            destino.estado_cliente = origen.estado_cliente
            destino.oportunidad = origen.oportunidad
            destino.responsable = origen.responsable
            destino.prioridad_cobro = origen.prioridad_cobro
            if origen.miro_url:
                destino.miro_url = origen.miro_url
            if origen.fathoms_url:
                destino.fathoms_url = origen.fathoms_url
            if origen.arreglo_closer:
                destino.arreglo_closer = origen.arreglo_closer
            if origen.observaciones:
                destino.observaciones = origen.observaciones
            destino.fecha_baja = origen.fecha_baja
            if origen.canal_discord and not destino.canal_discord:
                destino.canal_discord = origen.canal_discord

            _recalcular_totales_cliente(destino)
            origen.delete()
            flush()
            return _cliente_base_dict(destino)

    def eliminar_cliente(self, cliente_id: int) -> bool:
        filepaths: list[str] = []
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            for transcript in list(cliente.discord_transcripts):
                if transcript.filepath:
                    filepaths.append(transcript.filepath)
                transcript.delete()

            cliente.delete()

        for filepath in filepaths:
            path = resolve_transcript_filepath(filepath)
            if path and path.is_file():
                path.unlink()

        upload_dir = _discord_client_dir(cliente_id)
        if upload_dir.exists():
            shutil.rmtree(upload_dir, ignore_errors=True)

        comprobantes_dir = _comprobantes_dir(cliente_id)
        if comprobantes_dir.exists():
            shutil.rmtree(comprobantes_dir, ignore_errors=True)

        return True

    def crear_cuota(self, cliente_id: int, data: CuotaCreate) -> dict | None:
        if data.monto_usd <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            cuota_kwargs = {
                "cliente": cliente,
                "monto_usd": data.monto_usd,
                "fecha_vence": data.fecha_vence,
                "estado": "pendiente",
            }
            nota = normalizar_nota_cuota(data.notas) if data.notas else TIPO_DEFAULT
            if nota not in CUOTA_NOTAS_VALIDAS:
                raise HTTPException(status_code=400, detail="Tipo de cuota inválido.")
            cuota_kwargs["notas"] = nota

            if data.numero_cuota is not None:
                cuota_kwargs["numero_cuota"] = data.numero_cuota
            elif nota not in NOTAS_SIN_NUMERO:
                usados = [
                    c.numero_cuota
                    for c in cliente.cuotas
                    if getattr(c, "numero_cuota", None)
                ]
                auto_idx = 1
                while auto_idx in usados:
                    auto_idx += 1
                # Si no hay números manuales, seguir por cantidad de cobranza + 1
                if not usados:
                    auto_idx = sum(
                        1
                        for c in cliente.cuotas
                        if (normalizar_nota_cuota(c.notas) or TIPO_DEFAULT) not in NOTAS_SIN_NUMERO
                    ) + 1
                cuota_kwargs["numero_cuota"] = auto_idx

            if nota in NOTAS_PROYECCION and data.fecha_inicio and data.duracion_meses:
                cliente.fecha_inicio = data.fecha_inicio
                cliente.duracion_dias = data.duracion_meses * 30
                cliente.fecha_vencimiento = _add_months(data.fecha_inicio, data.duracion_meses)
                cliente.estado_cliente = "vigente"
                cliente.fecha_baja = None

            cuota = Cuota(**cuota_kwargs)
            _recalcular_totales_cliente(cliente)
            cuotas = list(cliente.cuotas)
            return _cuota_to_dict(cuota, cuotas)

    def actualizar_cuota(self, cliente_id: int, cuota_id: int, patch: CuotaPatch) -> dict | None:
        payload = patch.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="No se enviaron campos para actualizar.")

        if "estado" in payload and payload["estado"] not in ESTADOS_CUOTA_VALIDOS:
            raise HTTPException(status_code=400, detail="Estado de cuota inválido.")

        if "monto_usd" in payload and payload["monto_usd"] <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")

        if "numero_cuota" in payload and payload["numero_cuota"] is not None and payload["numero_cuota"] < 1:
            raise HTTPException(status_code=400, detail="El número de cuota debe ser mayor a cero.")

        if "notas" in payload:
            if payload["notas"]:
                nota = normalizar_nota_cuota(payload["notas"])
                if nota not in CUOTA_NOTAS_VALIDAS:
                    raise HTTPException(status_code=400, detail="Tipo de cuota inválido.")
                payload["notas"] = nota
            else:
                payload["notas"] = TIPO_DEFAULT

        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return None

            # "pagado" = registrar pago del saldo. pendiente/vencido = limpiar imputaciones.
            estado_in = payload.pop("estado", None)
            tiene_fecha_pago = "fecha_pago" in payload
            fecha_pago_patch = payload.pop("fecha_pago", None) if tiene_fecha_pago else None

            for field, value in payload.items():
                setattr(cuota, field, value)

            if estado_in == "pagado" or (
                estado_in is None
                and tiene_fecha_pago
                and fecha_pago_patch
                and cuota.estado != "pagado"
            ):
                saldo = saldo_pendiente(cuota)
                if saldo > 0:
                    registrar_pago(
                        cliente,
                        monto=saldo,
                        fecha=fecha_pago_patch or _today(),
                        origen="manual",
                        notas=f"cierre cuota #{cuota.id}",
                        hoy=_today(),
                    )
                if tiene_fecha_pago:
                    nueva_fecha = fecha_pago_patch or _today()
                    cuota.fecha_pago = nueva_fecha
                    for imp in list(cuota.imputaciones):
                        if imp.pago is not None:
                            imp.pago.fecha = nueva_fecha
            elif estado_in in ("pendiente", "vencido"):
                if transferido_saliente(cuota) > 0:
                    revertir_transferencias_salientes(cuota, hoy=_today())
                if list(cuota.imputaciones):
                    _limpiar_imputaciones_cuota(cuota)
                else:
                    cuota.fecha_pago = None
            elif tiene_fecha_pago:
                cuota.fecha_pago = fecha_pago_patch or None

            _recalcular_totales_cliente(cliente)

            if estado_in in ("pendiente", "vencido"):
                cuota.estado = estado_in
                cuota.fecha_pago = None
            elif estado_in == "parcialmente_pagada" and cuota.estado != "pagado":
                cuota.estado = "parcialmente_pagada"

            cuotas = list(cliente.cuotas)
            return _cuota_to_dict(cuota, cuotas)

    def eliminar_cuota(self, cliente_id: int, cuota_id: int) -> bool:
        comprobante_paths: list[str] = []
        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return False

            comprobante_paths = [item.filepath for item in cuota.comprobantes]
            cuota.delete()
            _recalcular_totales_cliente(cliente)

        for path in comprobante_paths:
            _unlink_comprobante(path)
        return True

    def marcar_cuota_pagada(self, cliente_id: int, cuota_id: int) -> dict | None:
        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return None

            recalcular_cuotas_cliente(cliente, _today())
            saldo = saldo_pendiente(cuota)
            if saldo > 0:
                registrar_pago(
                    cliente,
                    monto=saldo,
                    fecha=_today(),
                    origen="manual",
                    notas=f"marcar pagada cuota #{cuota.id}",
                    hoy=_today(),
                )
            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in cliente.cuotas:
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            cuotas = list(cliente.cuotas)
            return _cuota_to_dict(cuota, cuotas)

    def mover_saldo_cuota(
        self,
        cliente_id: int,
        cuota_origen_id: int,
        cuota_destino_id: int,
    ) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            origen = next((c for c in cliente.cuotas if c.id == cuota_origen_id), None)
            destino = next((c for c in cliente.cuotas if c.id == cuota_destino_id), None)
            if not origen or not destino:
                return None
            try:
                result = absorber_cuota_en_destino(cliente, origen, destino, hoy=_today())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in list(cliente.cuotas):
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            cuotas = list(cliente.cuotas)
            destino_fresh = next((c for c in cuotas if c.id == cuota_destino_id), None)
            return {
                "absorcion": result,
                "destino": _cuota_to_dict(destino_fresh, cuotas) if destino_fresh else None,
            }

    def registrar_pago_cliente(
        self,
        cliente_id: int,
        *,
        monto_usd: Decimal,
        fecha: date | None = None,
        notas: str | None = None,
        origen: str = "manual",
        cuota_id: int | None = None,
    ) -> dict | None:
        if monto_usd <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            fecha_pago = fecha or _today()
            try:
                pago, imputaciones = registrar_pago(
                    cliente,
                    monto=monto_usd,
                    fecha=fecha_pago,
                    origen=origen,
                    notas=notas,
                    hoy=_today(),
                    cuota_id=cuota_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in cliente.cuotas:
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            flush()
            data = pago_to_dict(pago)
            data["imputaciones_resumen"] = imputaciones
            return data

    def mover_imputacion_cliente(
        self,
        cliente_id: int,
        imputacion_id: int,
        cuota_destino_id: int,
    ) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            try:
                result = mover_imputacion_a_cuota(
                    cliente,
                    imputacion_id,
                    cuota_destino_id,
                    hoy=_today(),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in cliente.cuotas:
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            return result

    def actualizar_imputacion_cliente(
        self,
        cliente_id: int,
        imputacion_id: int,
        *,
        monto_usd: Decimal | None = None,
        fecha: date | None = None,
    ) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            try:
                result = actualizar_imputacion(
                    cliente,
                    imputacion_id,
                    monto_usd=monto_usd,
                    fecha=fecha,
                    hoy=_today(),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in cliente.cuotas:
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            cuota = next((c for c in cliente.cuotas if c.id == result["cuota_id"]), None)
            return {
                "imputacion": result,
                "cuota": _cuota_to_dict(cuota, list(cliente.cuotas)) if cuota else None,
            }

    def eliminar_imputacion_cliente(self, cliente_id: int, imputacion_id: int) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            try:
                result = eliminar_imputacion(cliente, imputacion_id, hoy=_today())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            pagado = Decimal("0")
            adeudado = Decimal("0")
            for c in cliente.cuotas:
                saldos = cuota_saldos_dict(c)
                pagado += saldos["monto_pagado_usd"]
                adeudado += saldos["saldo_pendiente_usd"]
            cliente.total_pagado_usd = pagado
            cliente.total_adeudado_usd = adeudado
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            return result

    def historial_pagos_cliente(self, cliente_id: int) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            recalcular_cuotas_cliente(cliente, _today())
            return historial_cliente(cliente)

    def generar_plan_desde_arreglo(
        self,
        cliente_id: int,
        data: dict | None = None,
    ) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            if data:
                parsed = build_plan_cuotas(
                    total_usd=data["total_usd"],
                    cantidad_cuotas=data["cantidad_cuotas"],
                    monto_cuota_usd=data["monto_cuota_usd"],
                    fecha_inicio=data["fecha_inicio"],
                    sena_usd=data.get("sena_usd") or Decimal("0"),
                )
            else:
                parsed = parse_mensaje_venta(cliente.arreglo_closer)

            if not parsed.ok:
                return {
                    "generado": False,
                    "faltantes": parsed.faltantes,
                    "cuotas": [],
                    "mensaje": (
                        "Faltan datos para el plan: "
                        + ", ".join(parsed.faltantes)
                    ),
                }

            # No duplicar plan de venta si ya hay cuotas de venta/seña.
            existentes = [
                c for c in cliente.cuotas
                if (normalizar_nota_cuota(c.notas) or TIPO_DEFAULT) in {"sena", "cuota_venta"}
            ]
            if existentes:
                return {
                    "generado": False,
                    "faltantes": [],
                    "cuotas": [],
                    "mensaje": (
                        "Ya hay cuotas de venta/seña. Borralas antes de regenerar el plan."
                    ),
                }

            creadas = []
            for item in parsed.cuotas:
                cuota = Cuota(
                    cliente=cliente,
                    monto_usd=item["monto_usd"],
                    fecha_vence=item["fecha_vence"],
                    estado="pendiente",
                    notas=item["notas"],
                    numero_cuota=item.get("numero_cuota"),
                    arrastre_usd=Decimal("0"),
                    transferido_usd=Decimal("0"),
                )
                creadas.append(cuota)
            if not cliente.fecha_inicio:
                cliente.fecha_inicio = parsed.fecha_inicio
            _recalcular_totales_cliente(cliente)
            flush()
            cuotas = list(cliente.cuotas)
            return {
                "generado": True,
                "faltantes": [],
                "cuotas": [_cuota_to_dict(c, cuotas) for c in creadas],
                "mensaje": (
                    f"Plan generado: seña {parsed.sena_usd} + "
                    f"{parsed.cantidad_cuotas} cuotas de {parsed.monto_cuota_usd}"
                ),
            }

    async def subir_comprobante_cuota(
        self,
        cliente_id: int,
        cuota_id: int,
        file: UploadFile,
        pago_id: int | None = None,
    ) -> dict | None:
        filename = (file.filename or "").strip()
        ext = _comprobante_ext(filename, file.content_type)
        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="El archivo está vacío.")
        if len(content) > MAX_COMPROBANTE_BYTES:
            raise HTTPException(status_code=400, detail="El comprobante supera el límite de 8 MB.")

        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return None

            pago = None
            if pago_id is not None:
                pago = Pago.get(id=pago_id)
                if not pago or pago.cliente.id != cliente.id:
                    raise HTTPException(status_code=404, detail="Pago no encontrado.")
                # El pago debe estar imputado a esta cuota.
                if not any(i.cuota.id == cuota.id for i in pago.imputaciones):
                    raise HTTPException(
                        status_code=400,
                        detail="El pago no pertenece a esta cuota.",
                    )

            target_dir = _comprobantes_dir(cliente_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            filename_disk = f"{cuota_id}-{uuid.uuid4().hex}{ext}"
            target_path = (target_dir / filename_disk).resolve()
            target_path.write_bytes(content)

            # Guardar relativo a UPLOAD_DIR para que funcione en Docker y local.
            stored_path = str(Path("comprobantes") / str(cliente_id) / filename_disk)

            CuotaComprobante(
                cuota=cuota,
                pago=pago,
                filepath=stored_path,
                nombre=Path(filename).name[:255] if filename else filename_disk,
            )
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()
            flush()
            cuotas = list(cliente.cuotas)
            return _cuota_to_dict(cuota, cuotas)

    def obtener_comprobante_cuota(
        self,
        cliente_id: int,
        cuota_id: int,
        comprobante_id: int,
    ) -> tuple[Path, str, str] | None:
        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return None

            item = CuotaComprobante.get(id=comprobante_id, cuota=cuota)
            if not item:
                return None

            file_path = _resolve_comprobante_path(item.filepath)
            if not file_path:
                raise HTTPException(
                    status_code=404,
                    detail="El archivo del comprobante no está en el servidor.",
                )

            nombre = item.nombre or file_path.name
            media = COMPROBANTE_MEDIA.get(file_path.suffix.lower(), "application/octet-stream")
            return file_path, nombre, media

    def eliminar_comprobante_cuota(
        self,
        cliente_id: int,
        cuota_id: int,
        comprobante_id: int,
    ) -> bool:
        old_path: str | None = None
        with db_session:
            cliente, cuota = _get_cuota_cliente(cliente_id, cuota_id)
            if not cliente or not cuota:
                return False

            item = CuotaComprobante.get(id=comprobante_id, cuota=cuota)
            if not item:
                return False

            old_path = item.filepath
            item.delete()
            cliente.updated_at = datetime.utcnow()
            _marcar_cambio_caja()

        _unlink_comprobante(old_path)
        return True

    def crear_observacion(self, cliente_id: int, data: ObservacionCreate) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            observacion = Observacion(
                cliente=cliente,
                autor=data.autor.strip(),
                texto=data.texto.strip(),
            )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _observacion_to_dict(observacion)

    def eliminar_observacion(self, cliente_id: int, observacion_id: int) -> bool:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            observacion = Observacion.get(id=observacion_id, cliente=cliente)
            if not observacion:
                return False

            observacion.delete()
            cliente.updated_at = datetime.utcnow()
            return True

    def listar_proximos_pasos(self, cliente_id: int) -> list[dict] | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None
            pasos = _sort_proximos_pasos(list(cliente.proximos_pasos))
            return [_proximos_pasos_to_dict(p) for p in pasos]

    def crear_proximos_pasos(self, cliente_id: int, data: ProximosPasosCreate) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            contenido = data.contenido.strip() or "—"

            paso = ProximosPasos(
                cliente=cliente,
                fecha_llamada=data.fecha_llamada,
                mentor=data.mentor.strip(),
                contenido=contenido,
                link=data.link,
            )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _proximos_pasos_to_dict(paso)

    def actualizar_proximos_pasos(self, cliente_id: int, paso_id: int, data: ProximosPasosPatch) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            paso = ProximosPasos.get(id=paso_id, cliente=cliente)
            if not paso:
                return None

            contenido = data.contenido.strip() or "—"

            paso.fecha_llamada = data.fecha_llamada
            paso.mentor = data.mentor.strip()
            paso.contenido = contenido
            paso.link = data.link
            cliente.updated_at = datetime.utcnow()
            flush()
            return _proximos_pasos_to_dict(paso)

    def eliminar_proximos_pasos(self, cliente_id: int, paso_id: int) -> bool:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            paso = ProximosPasos.get(id=paso_id, cliente=cliente)
            if not paso:
                return False

            paso.delete()
            cliente.updated_at = datetime.utcnow()
            return True

    def crear_miro_board(self, cliente_id: int, data: MiroBoardCreate) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            board = MiroBoard(
                cliente=cliente,
                titulo=_normalize_miro_titulo(data.titulo),
                url=data.url.strip(),
            )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _miro_board_to_dict(board)

    def actualizar_miro_board(self, cliente_id: int, miro_id: int, patch: MiroBoardPatch) -> dict | None:
        payload = patch.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="No se enviaron campos para actualizar.")

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            board = MiroBoard.get(id=miro_id, cliente=cliente)
            if not board:
                return None

            for field, value in payload.items():
                if isinstance(value, str):
                    value = value.strip()
                    if field == "titulo":
                        value = _normalize_miro_titulo(value)
                setattr(board, field, value)

            cliente.updated_at = datetime.utcnow()
            flush()
            return _miro_board_to_dict(board)

    def eliminar_miro_board(self, cliente_id: int, miro_id: int) -> bool:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            board = MiroBoard.get(id=miro_id, cliente=cliente)
            if not board:
                return False

            board.delete()
            cliente.updated_at = datetime.utcnow()
            return True

    def crear_fathom_board(self, cliente_id: int, data: FathomBoardCreate) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            board = FathomBoard(
                cliente=cliente,
                titulo=_normalize_board_titulo(data.titulo),
                url=data.url.strip(),
            )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _fathom_board_to_dict(board)

    def actualizar_fathom_board(self, cliente_id: int, fathom_id: int, patch: FathomBoardPatch) -> dict | None:
        payload = patch.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="No se enviaron campos para actualizar.")

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            board = FathomBoard.get(id=fathom_id, cliente=cliente)
            if not board:
                return None

            for field, value in payload.items():
                if isinstance(value, str):
                    value = value.strip()
                    if field == "titulo":
                        value = _normalize_board_titulo(value)
                setattr(board, field, value)

            cliente.updated_at = datetime.utcnow()
            flush()
            return _fathom_board_to_dict(board)

    def eliminar_fathom_board(self, cliente_id: int, fathom_id: int) -> bool:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            board = FathomBoard.get(id=fathom_id, cliente=cliente)
            if not board:
                return False

            board.delete()
            cliente.updated_at = datetime.utcnow()
            return True

    async def crear_discord_transcript(
        self,
        cliente_id: int,
        file: UploadFile,
        titulo: str | None = None,
    ) -> dict | None:
        filename = (file.filename or "").strip()
        if not filename.lower().endswith(".txt"):
            raise HTTPException(status_code=400, detail="Solo se permiten archivos .txt.")

        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="El archivo está vacío.")
        if len(content) > MAX_DISCORD_TXT_BYTES:
            raise HTTPException(status_code=400, detail="El archivo supera el límite de 5 MB.")

        display_titulo = _normalize_board_titulo(titulo.strip()) if titulo and titulo.strip() else _normalize_board_titulo(
            Path(filename).stem
        )
        canal_slug = display_titulo.lower().replace(" ", "-")
        hoy = date.today()
        categoria = "manual"

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            target_dir = _discord_client_dir(cliente_id)
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{hoy.isoformat()}-{uuid.uuid4().hex}.txt"
            target_path.write_bytes(content)

            existente = DiscordTranscript.get(canal=canal_slug, fecha=hoy)
            if existente:
                existente.filepath = str(target_path)
                existente.mensajes = 0
                existente.cliente = cliente
                transcript = existente
            else:
                transcript = DiscordTranscript(
                    cliente=cliente,
                    canal=canal_slug,
                    categoria=categoria,
                    fecha=hoy,
                    filepath=str(target_path),
                    mensajes=0,
                )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _discord_transcript_to_dict(transcript)

    def actualizar_discord_transcript(self, cliente_id: int, transcript_id: int, canal: str) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            transcript = DiscordTranscript.get(id=transcript_id, cliente=cliente)
            if not transcript:
                return None

            transcript.canal = _normalize_board_titulo(canal).lower().replace(" ", "-")
            cliente.updated_at = datetime.utcnow()
            flush()
            return _discord_transcript_to_dict(transcript)

    def eliminar_discord_transcript(self, cliente_id: int, transcript_id: int) -> bool:
        filepath: str | None = None
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            transcript = DiscordTranscript.get(id=transcript_id, cliente=cliente)
            if not transcript:
                return False

            filepath = transcript.filepath
            transcript.delete()
            cliente.updated_at = datetime.utcnow()

        if filepath:
            file_path = resolve_transcript_filepath(filepath)
            if file_path and file_path.is_file():
                file_path.unlink()
        return True

    def obtener_discord_transcript_archivo(self, cliente_id: int, transcript_id: int) -> tuple[Path, str] | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            transcript = DiscordTranscript.get(id=transcript_id, cliente=cliente)
            if not transcript:
                return None

            file_path = resolve_transcript_filepath(transcript.filepath)
            if not file_path or not file_path.is_file():
                return None

            return file_path, file_path.name

    def crear_documento_link(self, cliente_id: int, data: DocumentoLinkCreate) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            link = DocumentoLink(
                cliente=cliente,
                titulo=_normalize_board_titulo(data.titulo),
                url=data.url.strip(),
            )
            cliente.updated_at = datetime.utcnow()
            flush()
            return _documento_link_to_dict(link)

    def actualizar_documento_link(self, cliente_id: int, link_id: int, patch: DocumentoLinkPatch) -> dict | None:
        payload = patch.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(status_code=400, detail="No se enviaron campos para actualizar.")

        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            link = DocumentoLink.get(id=link_id, cliente=cliente)
            if not link:
                return None

            for field, value in payload.items():
                if isinstance(value, str):
                    value = value.strip()
                    if field == "titulo":
                        value = _normalize_board_titulo(value)
                setattr(link, field, value)

            cliente.updated_at = datetime.utcnow()
            flush()
            return _documento_link_to_dict(link)

    def eliminar_documento_link(self, cliente_id: int, link_id: int) -> bool:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return False

            link = DocumentoLink.get(id=link_id, cliente=cliente)
            if not link:
                return False

            link.delete()
            cliente.updated_at = datetime.utcnow()
            return True

    def listar_discord_transcripts_cliente(self, cliente_id: int) -> list[dict] | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            transcripts: list[DiscordTranscript] = []
            for t in DiscordTranscript.select():
                if t.cliente is not None and t.cliente.id == cliente_id:
                    transcripts.append(t)
            transcripts.sort(key=lambda t: t.creado_en or datetime.min, reverse=True)
            return [_discord_transcript_agent_list_dict(t) for t in transcripts]

    def obtener_discord_transcript_contenido(self, cliente_id: int, transcript_id: int) -> dict | None:
        with db_session:
            cliente = Cliente.get(id=cliente_id)
            if not cliente:
                return None

            transcript = DiscordTranscript.get(id=transcript_id, cliente=cliente)
            if not transcript:
                return None

            file_path = resolve_transcript_filepath(transcript.filepath)
            if not file_path or not file_path.is_file():
                return None

            return {
                "id": transcript.id,
                "canal": transcript.canal,
                "fecha": transcript.fecha,
                "mensajes": transcript.mensajes or 0,
                "contenido": file_path.read_text(encoding="utf-8"),
            }
