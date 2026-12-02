from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

EstadoCliente = Literal[
    "vigente",
    "proximo_a_vencer",
    "vencido",
    "pausa",
    "no_va_a_renovar",
    "llamada_recompra",
    "estan_bien",
    "inactivo",
]

EstadoEfectivo = Literal[
    "vigente",
    "proximo_a_vencer",
    "vencido",
    "pausa",
    "no_va_a_renovar",
    "llamada_recompra",
    "estan_bien",
    "inactivo",
]

PlanActual = Literal[
    "entry", "mid", "high", "mentoria", "boost", "advantage", "2k", "dfy",
    "juan_ai_mensual", "juan_ai_anual", "leverage_mensual", "leverage_anual",
]
Oportunidad = Literal["upsell_mid", "upsell_high", "upsell_boost", "upsell_advantage", "recompra", "consultar"]
PrioridadCobro = Literal["alta", "media", "baja"]
Responsable = Literal["lucas", "juampi", "juan", "ale"]
EstadoCuota = Literal["pendiente", "parcialmente_pagada", "pagado", "vencido"]
CuotaNotaTipo = Literal["cuota_venta", "cuota_upsell", "cuota_recompra", "sena", "posibilidad_upsell", "cuota_sistema"]
OrdenListado = Literal[
    "venc_asc",
    "venc_desc",
    "alta_asc",
    "alta_desc",
    "nombre_asc",
    "nombre_desc",
]


class CuotaComprobanteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    nombre: str
    pago_id: int | None = None
    created_at: datetime | None = None


class PagoImputacionResponse(BaseModel):
    id: int
    cuota_id: int
    monto_usd: Decimal
    fecha_vence: date | None = None
    nota_label: str | None = None


class PagoResponse(BaseModel):
    id: int
    cliente_id: int
    monto_usd: Decimal
    fecha: date
    origen: str | None = None
    notas: str | None = None
    created_at: datetime | None = None
    imputaciones: list[PagoImputacionResponse] = Field(default_factory=list)


class CuotaPagoItem(BaseModel):
    id: int
    pago_id: int
    monto_usd: Decimal
    fecha: date | None = None
    comprobantes: list[CuotaComprobanteResponse] = Field(default_factory=list)


class PagoCreate(BaseModel):
    monto_usd: Decimal
    fecha: date | None = None
    notas: str | None = None
    cuota_id: int | None = None


class MoverImputacionRequest(BaseModel):
    cuota_destino_id: int


class ImputacionPatch(BaseModel):
    monto_usd: Decimal | None = Field(default=None, gt=0)
    fecha: date | None = None


class CuotaEventoResponse(BaseModel):
    id: int
    cliente_id: int
    cuota_id: int | None = None
    cuota_destino_id: int | None = None
    tipo: str
    monto_usd: Decimal
    detalle: str | None = None
    fecha: date
    created_at: datetime | None = None


class CuotaHistorialPlanItem(BaseModel):
    cuota_id: int
    monto_plan_usd: Decimal
    fecha_vence: date | None = None
    tipo: CuotaNotaTipo
    estado: EstadoCuota
    arrastre_usd: Decimal = Decimal("0")
    transferido_usd: Decimal = Decimal("0")
    monto_exigido_usd: Decimal = Decimal("0")
    monto_pagado_usd: Decimal = Decimal("0")
    saldo_pendiente_usd: Decimal = Decimal("0")


class ClientePagosHistorialResponse(BaseModel):
    plan: list[CuotaHistorialPlanItem] = Field(default_factory=list)
    pagos: list[PagoResponse] = Field(default_factory=list)
    eventos: list[CuotaEventoResponse] = Field(default_factory=list)

class GenerarPlanRequest(BaseModel):
    total_usd: Decimal
    cantidad_cuotas: int = Field(ge=1, le=36)
    monto_cuota_usd: Decimal
    fecha_inicio: date
    sena_usd: Decimal = Decimal("0")


class GenerarPlanResponse(BaseModel):
    generado: bool
    faltantes: list[str] = Field(default_factory=list)
    cuotas: list["CuotaResponse"] = Field(default_factory=list)
    mensaje: str | None = None


class CuotaResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    monto_usd: Decimal
    monto_plan_usd: Decimal | None = None
    arrastre_usd: Decimal = Decimal("0")
    transferido_usd: Decimal = Decimal("0")
    monto_exigido_usd: Decimal | None = None
    monto_pagado_usd: Decimal = Decimal("0")
    saldo_pendiente_usd: Decimal | None = None
    fecha_vence: date
    fecha_pago: date | None = None
    estado: EstadoCuota
    tipo: CuotaNotaTipo
    numero_cuota: int | None = None
    notas: str | None = None
    nota_label: str | None = None
    sugiere_mover: bool = False
    comprobantes: list[CuotaComprobanteResponse] = Field(default_factory=list)
    pagos: list[CuotaPagoItem] = Field(default_factory=list)
    created_at: datetime | None = None


class MoverSaldoCuotaRequest(BaseModel):
    cuota_destino_id: int


class AgentCobrosCuotaItem(BaseModel):
    cliente_id: int
    cliente_nombre: str
    monto_usd: float
    fecha_vence: date
    mes_vencimiento: str
    es_arrastre: bool
    estado: EstadoCuota
    tipo: CuotaNotaTipo


class AgentCobrosResponse(BaseModel):
    mes: str
    total_pendiente_usd: float
    cantidad: int
    cuotas: list[AgentCobrosCuotaItem] = Field(default_factory=list)


class AgentCobrosDetalleGrupo(BaseModel):
    total_usd: float
    cantidad: int
    detalle: list[AgentCobrosCuotaItem] = Field(default_factory=list)


class AgentCobrosArrastreResponse(BaseModel):
    mes: str
    cuotas: AgentCobrosDetalleGrupo
    recompras_upsells: AgentCobrosDetalleGrupo
    total_general_usd: float


class AgentProyeccionCuotaItem(BaseModel):
    cliente_id: int
    cliente_nombre: str
    monto_usd: float
    fecha_vence: date
    estado: EstadoCuota


class AgentProyeccionGrupo(BaseModel):
    cantidad: int
    monto_usd: float
    cuotas: list[AgentProyeccionCuotaItem] = Field(default_factory=list)


class AgentProyeccionesResponse(BaseModel):
    mes: str
    total_proyectado_usd: float
    recompras: AgentProyeccionGrupo
    upsells: AgentProyeccionGrupo


class AgentPlataDelDia(BaseModel):
    total: float
    caja_1: float
    caja_2: float
    caja_3: float = 0


class AgentPlataDiaResponse(BaseModel):
    fecha: date
    plata_del_dia: AgentPlataDelDia


class AgentCobradoSemanaRango(BaseModel):
    desde: date
    hasta: date


class AgentCobradoDiaItem(BaseModel):
    fecha: date
    dia: str
    total: float
    caja_1: float
    caja_2: float
    caja_3: float = 0


class AgentCobradoSemanaTotales(BaseModel):
    caja_1: float
    caja_2: float
    caja_3: float = 0


class AgentCobradoSemanaResponse(BaseModel):
    semana: AgentCobradoSemanaRango
    total: float
    por_dia: list[AgentCobradoDiaItem] = Field(default_factory=list)
    totales: AgentCobradoSemanaTotales


class AgentCobradoMesResponse(BaseModel):
    mes: str
    total: float
    caja_1: float
    caja_2: float
    caja_3: float = 0


class AgentCuotaBuscarItem(BaseModel):
    cuota_id: int
    cliente_nombre: str
    monto_usd: float
    fecha_vence: date
    estado: EstadoCuota
    tipo: CuotaNotaTipo


class AgentCuotaBuscarResponse(BaseModel):
    cuotas: list[AgentCuotaBuscarItem] = Field(default_factory=list)


class AgentCuotaIdRequest(BaseModel):
    cuota_id: int = Field(gt=0)


class AgentCuotaAccionResponse(BaseModel):
    cuota_id: int
    cliente_nombre: str
    monto_usd: float
    estado: EstadoCuota
    fecha_pago: date | None = None
    mensaje: str | None = None


class CuotaCreate(BaseModel):
    monto_usd: Decimal
    fecha_vence: date
    notas: str | None = "cuota_venta"
    numero_cuota: int | None = Field(default=None, ge=1, le=99)
    fecha_inicio: date | None = None
    duracion_meses: int | None = Field(default=None, ge=1, le=12)


class CuotaPatch(BaseModel):
    monto_usd: Decimal | None = None
    fecha_vence: date | None = None
    notas: str | None = None
    numero_cuota: int | None = Field(default=None, ge=1, le=99)
    estado: EstadoCuota | None = None
    fecha_pago: date | None = None


class ObservacionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    autor: str
    texto: str
    created_at: datetime | None = None


class ObservacionCreate(BaseModel):
    autor: str = Field(min_length=1, max_length=255)
    texto: str = Field(min_length=1)


class ProximosPasosResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    fecha_llamada: date
    mentor: str
    contenido: str
    link: str | None = None
    created_at: datetime | None = None


class ProximosPasosCreate(BaseModel):
    fecha_llamada: date
    mentor: str = Field(min_length=1, max_length=100)
    contenido: str = ""
    link: str | None = None

    @field_validator("link")
    @classmethod
    def normalize_link(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None

    @model_validator(mode="after")
    def require_contenido_or_link(self) -> "ProximosPasosCreate":
        if not self.contenido.strip() and not self.link:
            raise ValueError("Completá próximos pasos o el link de Google Docs.")
        return self


class ProximosPasosPatch(ProximosPasosCreate):
    pass


class MiroBoardResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    titulo: str
    url: str
    created_at: datetime | None = None


class MiroBoardCreate(BaseModel):
    titulo: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1)


class MiroBoardPatch(BaseModel):
    titulo: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1)


class FathomBoardResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    titulo: str
    url: str
    created_at: datetime | None = None


class FathomBoardCreate(BaseModel):
    titulo: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1)


class FathomBoardPatch(BaseModel):
    titulo: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1)


class DiscordTranscriptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int | None = None
    canal: str
    categoria: str
    fecha: date
    filepath: str
    mensajes: int = 0
    creado_en: datetime | None = None


class DiscordTranscriptPatch(BaseModel):
    canal: str | None = Field(default=None, min_length=1, max_length=100)


class AgentDiscordTranscriptItem(BaseModel):
    id: int
    canal: str
    categoria: str
    fecha: date
    mensajes: int = 0


class AgentDiscordTranscriptResponse(BaseModel):
    id: int
    cliente_id: int | None = None
    canal: str
    categoria: str
    fecha: date
    mensajes: int = 0
    creado_en: datetime | None = None


class AgentDiscordTranscriptContenido(BaseModel):
    id: int
    canal: str
    fecha: date
    mensajes: int = 0
    contenido: str


class AgentDiscordUpdateMensaje(BaseModel):
    autor: str
    mensaje: str
    fecha: str


class AgentDiscordUpdatesResponse(BaseModel):
    canal: str
    mensajes: list[AgentDiscordUpdateMensaje] = Field(default_factory=list)


class AgentClienteResumen(BaseModel):
    id: int
    nombre: str
    plan_actual: PlanActual
    estado_efectivo: EstadoEfectivo


class DocumentoLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cliente_id: int
    titulo: str
    url: str
    created_at: datetime | None = None


class DocumentoLinkCreate(BaseModel):
    titulo: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1)


class DocumentoLinkPatch(BaseModel):
    titulo: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1)


class ProximaCuotaResponse(BaseModel):
    id: int
    monto_usd: Decimal
    fecha_vence: date
    estado: EstadoCuota
    tipo: CuotaNotaTipo | None = None


class FormRespuesta(BaseModel):
    pregunta: str
    respuesta: str


class ClienteListItem(BaseModel):
    id: int
    nombre: str
    email: str
    emails: list[str] = Field(default_factory=list)
    canal_discord: str | None = None
    clave_classroom: str | None = None
    plan_actual: PlanActual
    fecha_inicio: date | None = None
    fecha_vencimiento: date | None = None
    estado_cliente: EstadoCliente
    estado_efectivo: EstadoEfectivo
    dias_restantes: int | None = None
    oportunidad: Oportunidad | None = None
    responsable: Responsable | None = None
    prioridad_cobro: PrioridadCobro | None = None
    total_pagado_usd: Decimal
    total_adeudado_usd: Decimal
    miro_url: str | None = None
    fathom_last_call: date | None = None
    fathom_last_call_url: str | None = None
    miros: list[MiroBoardResponse] = Field(default_factory=list)
    ultimo_proximos_pasos: ProximosPasosResponse | None = None
    solo_sena: bool = False


class CobranzaItem(ClienteListItem):
    proxima_cuota: ProximaCuotaResponse | None = None


class DashboardDetalleItem(BaseModel):
    cliente_id: int
    nombre: str
    plan_actual: PlanActual
    monto_usd: Decimal
    subtitulo: str | None = None
    estado_efectivo: EstadoEfectivo | None = None
    tipo: CuotaNotaTipo | None = None
    origen: str | None = None
    fecha: date | None = None
    grupo: str | None = None
    grupo_key: str | None = None


class DashboardMesCobranza(BaseModel):
    mes: str
    cobrado_usd: Decimal
    pendiente_usd: Decimal
    total_usd: Decimal


class DashboardEstadoCount(BaseModel):
    estado: str
    label: str
    count: int


class DashboardPlanAdeudo(BaseModel):
    plan: PlanActual
    monto_usd: Decimal
    clientes: int


class DashboardGraficos(BaseModel):
    cobranza_mensual: list[DashboardMesCobranza] = Field(default_factory=list)
    estados_clientes: list[DashboardEstadoCount] = Field(default_factory=list)
    adeudo_por_plan: list[DashboardPlanAdeudo] = Field(default_factory=list)


class DashboardProyeccionItem(BaseModel):
    cliente_id: int
    nombre: str
    plan_actual: PlanActual
    monto_usd: Decimal
    subtitulo: str | None = None
    responsable: Responsable | None = None
    tipo: CuotaNotaTipo | None = None
    grupo: str | None = None
    grupo_key: str | None = None


class DashboardResumen(BaseModel):
    mes_label: str
    mes: int
    anio: int
    cuotas_a_cobrar_usd: Decimal
    proyeccion_usd: Decimal
    caja_1_usd: Decimal | None = None
    caja_2_usd: Decimal
    caja_2_cobrado_usd: Decimal = 0
    caja_2_cobrado_total_usd: Decimal = 0
    caja_3_pendiente_usd: Decimal = 0
    total_mes_usd: Decimal


class DashboardDetalles(BaseModel):
    cuotas: list[DashboardDetalleItem] = Field(default_factory=list)
    proyeccion: list[DashboardProyeccionItem] = Field(default_factory=list)
    cobrado: list[DashboardDetalleItem] = Field(default_factory=list)
    semana: list[DashboardDetalleItem] = Field(default_factory=list)
    sistemas_pendientes: list[DashboardDetalleItem] = Field(default_factory=list)


class DashboardMesProyeccion(BaseModel):
    mes: int
    anio: int
    mes_label: str
    cuotas_usd: Decimal = 0
    upsell_usd: Decimal = 0
    recompra_usd: Decimal = 0
    sistemas_usd: Decimal = 0


class DashboardCajaParte(BaseModel):
    cobrado_usd: Decimal = 0
    pendiente_usd: Decimal = 0
    total_usd: Decimal = 0


class DashboardMesCajas(BaseModel):
    venta: DashboardCajaParte
    upsell: DashboardCajaParte
    recompra: DashboardCajaParte
    sistemas: DashboardCajaParte | None = None
    caja_1_usd: Decimal = 0
    caja_2_usd: Decimal = 0
    caja_3_usd: Decimal = 0
    venta_nueva_usd: Decimal = 0
    cuota_venta_usd: Decimal = 0


class DashboardDiaSemana(BaseModel):
    fecha: date
    weekday: int
    label: str
    cobrado_usd: Decimal = 0
    caja1_usd: Decimal = 0
    caja2_usd: Decimal = 0
    caja3_usd: Decimal = 0


class DashboardSemana(BaseModel):
    inicio: date
    fin: date
    total_usd: Decimal = 0
    dias: list[DashboardDiaSemana] = Field(default_factory=list)


class VentasNuevasPatch(BaseModel):
    periodo: str = Field(pattern=r"^\d{4}-\d{2}$")
    claves: list[str] = Field(min_length=1, max_length=500)
    nueva: bool


class DashboardResponse(BaseModel):
    resumen: DashboardResumen
    detalles: DashboardDetalles = Field(default_factory=DashboardDetalles)
    proyeccion_meses: list[DashboardMesProyeccion] = Field(default_factory=list)
    mes_cajas: DashboardMesCajas | None = None
    semana: DashboardSemana | None = None
    ultima_actualizacion: datetime | None = None
    ultima_actualizacion_label: str | None = None


class ClienteResponse(ClienteListItem):
    session_id: int | None = None
    fecha_inicio: date | None = None
    duracion_dias: int | None = None
    fecha_recompra: date | None = None
    fathoms_url: str | None = None
    arreglo_closer: str | None = None
    miros: list[MiroBoardResponse] = Field(default_factory=list)
    fathoms: list[FathomBoardResponse] = Field(default_factory=list)
    discord_transcripts: list[DiscordTranscriptResponse] = Field(default_factory=list)
    documento_links: list[DocumentoLinkResponse] = Field(default_factory=list)
    observaciones: list[ObservacionResponse] = Field(default_factory=list)
    proximos_pasos: list[ProximosPasosResponse] = Field(default_factory=list)
    fecha_alta: datetime | None = None
    fecha_baja: datetime | None = None
    updated_at: datetime | None = None
    cuotas: list[CuotaResponse] = Field(default_factory=list)
    formulario_onboarding: list[FormRespuesta] = Field(default_factory=list)


class AgentClienteResponse(ClienteListItem):
    session_id: int | None = None
    fecha_inicio: date | None = None
    duracion_dias: int | None = None
    fecha_recompra: date | None = None
    fathoms_url: str | None = None
    arreglo_closer: str | None = None
    miros: list[MiroBoardResponse] = Field(default_factory=list)
    fathoms: list[FathomBoardResponse] = Field(default_factory=list)
    discord_transcripts: list[AgentDiscordTranscriptResponse] = Field(default_factory=list)
    documento_links: list[DocumentoLinkResponse] = Field(default_factory=list)
    observaciones: list[ObservacionResponse] = Field(default_factory=list)
    proximos_pasos: list[ProximosPasosResponse] = Field(default_factory=list)
    fecha_alta: datetime | None = None
    fecha_baja: datetime | None = None
    updated_at: datetime | None = None
    cuotas: list[CuotaResponse] = Field(default_factory=list)
    formulario_onboarding: list[FormRespuesta] = Field(default_factory=list)


class ClienteCreate(BaseModel):
    nombre: str = Field(min_length=1, max_length=255)
    email: EmailStr | None = None
    emails: list[EmailStr] | None = None
    plan_actual: PlanActual
    session_id: int | None = None
    fecha_inicio: date | None = None
    duracion_dias: int | None = None
    fecha_vencimiento: date | None = None
    fecha_recompra: date | None = None
    estado_cliente: EstadoCliente = "vigente"
    total_pagado_usd: Decimal = Decimal("0")
    total_adeudado_usd: Decimal = Decimal("0")
    observaciones: str | None = None


class ClientePatch(BaseModel):
    email: EmailStr | None = None
    emails: list[EmailStr] | None = None
    canal_discord: str | None = Field(default=None, max_length=100)
    estado_cliente: EstadoCliente | None = None
    plan_actual: PlanActual | None = None
    oportunidad: Oportunidad | None = None
    responsable: Responsable | None = None
    prioridad_cobro: PrioridadCobro | None = None
    miro_url: str | None = None
    fathoms_url: str | None = None
    arreglo_closer: str | None = None
    observaciones: str | None = None
    total_pagado_usd: Decimal | None = None
    total_adeudado_usd: Decimal | None = None
    fecha_inicio: date | None = None
    fecha_vencimiento: date | None = None
    fecha_recompra: date | None = None
    duracion_dias: int | None = None


class ClienteMigrarRequest(BaseModel):
    origen_id: int = Field(gt=0, description="Cliente que se migra y se elimina")
    destino_id: int = Field(gt=0, description="Cliente que conserva el nombre y recibe los datos")

    @model_validator(mode="after")
    def ids_distintos(self):
        if self.origen_id == self.destino_id:
            raise ValueError("origen_id y destino_id deben ser distintos.")
        return self


class AnalisisCashResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    total_usd: Decimal
    periodo: str
    titulo: str
    subtitulo: str
    historia: str
    fuentes: str
    updated_at: datetime | None = None
    updated_by: str | None = None


class AnalisisCashPatch(BaseModel):
    total_usd: Decimal | None = None
    periodo: str | None = Field(default=None, max_length=120)
    titulo: str | None = Field(default=None, max_length=255)
    subtitulo: str | None = Field(default=None, max_length=255)
    historia: str | None = None
    fuentes: str | None = None


class AnalisisIAItem(BaseModel):
    id: str
    cliente_id: int | None = None
    cliente_nombre: str
    plan: PlanActual
    categoria: str | None = None
    tipo: str | None = None
    urgencia: Literal["alta", "media", "baja"] | None = None
    status_crm: str | None = None
    programa: PlanActual | None = None
    monto_usd: float | int | None = None
    confianza: int | None = None
    evidencia: str | None = None
    accion: str | None = None
    titulo: str | None = None
    señal: str | None = None
    tendencia: str | None = None
    frase_cliente: str | None = None
    logros: list[str] = Field(default_factory=list)
    accion_reunion: str | None = None
    resumen: str | None = None
    analizado_at: datetime | None = None


class AnalisisIAResponse(BaseModel):
    ultimo_analisis_en: datetime | None = None
    proximo_analisis_en: datetime | None = None
    intervalo_dias: int = 2
    en_ejecucion: bool = False
    origen: str | None = None
    total_analizados: int = 0
    requieren_accion: int = 0
    clientes_analizados: list[AnalisisIAItem] = Field(default_factory=list)
    resultados: list[AnalisisIAItem] = Field(default_factory=list)
    error: str | None = None
