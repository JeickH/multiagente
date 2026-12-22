import Link from 'next/link';
import { useCallback, useEffect, useState } from 'react';
import Layout from '../components/Layout';
import { authedFetch } from '../lib/api';
import { fechaCalendario, fechaHoraCorta } from '../lib/fechas';
import {
  Alerta, Alertas, Asignacion, BarrasPorDia, DistribucionRespuesta, Embudo, Kpi, MapaCalor, duracion,
} from '../components/reportes/Graficos';

/**
 * Reporte semanal de conversaciones — una ventana en cada cuenta.
 *
 * Los lunes el cron anota en la cola la semana que cerró (lunes a domingo,
 * hora Colombia) y la genera; aquí se ven los que ya están y los que siguen en
 * cola. La ve el owner de cada cuenta; la cuenta de Gloma ve además las que
 * supervisa (selector de cuenta). El backend (`/reportes-semanales`) decide.
 *
 * Los reportes `manual` (hechos aparte, p. ej. los de Belfort para Arranquemos)
 * traen su propio HTML. Se muestra en un iframe con `sandbox="allow-scripts"`
 * SIN `allow-same-origin`: corre en un origen opaco y no puede leer la sesión
 * de la app ni llamar a la API con ella.
 */

type Cuenta = { team_id: number; nombre: string; propia: boolean };

type Resumen = {
  id: number;
  semana_inicio: string;
  semana_fin: string;
  estado: 'pendiente' | 'listo' | 'error';
  origen: 'automatico' | 'manual';
  titulo: string | null;
  creado_at: string;
  generado_at: string | null;
  conversaciones_activas: number | null;
  conversaciones_sin_responder: number | null;
};

type Pendiente = {
  conversacion_id: number;
  contacto: string;
  asignada_a: string;
  ultimo_mensaje_at: string;
  horas_esperando: number;
};

type Datos = {
  conversaciones_activas: number;
  conversaciones_nuevas: number;
  mensajes_entrantes: number;
  mensajes_bot: number;
  mensajes_asesor: number;
  mensajes_fallidos: number;
  conversaciones_con_asesor: number;
  conversaciones_sin_responder: number;
  conversaciones_abandonadas: number;
  ventas: number;
  ventas_valor_cop: number;
  primera_respuesta_mediana_min: number | null;
  respondidas_en_5_min_pct: number | null;
  hora_pico: number | null;
  por_dia: { fecha: string; nuevas: number; entrantes: number; salientes: number }[];
  por_asignacion: { nombre: string; conversaciones: number }[];
  pendientes: Pendiente[];
  semana_anterior: {
    conversaciones_activas: number;
    conversaciones_nuevas: number;
    mensajes_entrantes: number;
  };
  // Desde el 21-dic. Opcionales: los reportes generados antes no los traen.
  embudo?: { etapa: string; valor: number }[];
  distribucion_respuesta?: { rango: string; conversaciones: number }[];
  mapa_calor?: number[][];
  tendencia?: { semana: string; conversaciones_activas: number; conversaciones_nuevas: number; mensajes_entrantes: number }[];
  alertas?: Alerta[];
};

type Detalle = Resumen & { error: string | null; datos: Datos | null; html: string | null };

const ESTADO: Record<Resumen['estado'], { clase: string; label: string }> = {
  pendiente: { clase: 'bg-amber-100 text-amber-900', label: 'En cola' },
  listo: { clase: 'bg-gloma-soft-mint text-gloma-forest', label: 'Listo' },
  error: { clase: 'bg-red-100 text-red-800', label: 'Falló' },
};

const num = (n: number) => new Intl.NumberFormat('es-CO').format(n);
const cop = (n: number) =>
  new Intl.NumberFormat('es-CO', { style: 'currency', currency: 'COP', maximumFractionDigits: 0 }).format(n);

function rangoSemana(r: Resumen): string {
  return `${fechaCalendario(r.semana_inicio)} al ${fechaCalendario(r.semana_fin)}`;
}

function Seccion({ titulo, children, className = '' }: { titulo: string; children: React.ReactNode; className?: string }) {
  return (
    <section className={`viz-tarjeta rounded-xl p-5 ${className}`}>
      <h3 className="font-heading font-bold viz-tinta mb-4">{titulo}</h3>
      {children}
    </section>
  );
}

function Pendientes({ filas }: { filas: Pendiente[] }) {
  const [todas, setTodas] = useState(false);
  if (filas.length === 0) return <p className="text-sm viz-tinta-2">✅ Todas quedaron respondidas.</p>;
  const visibles = todas ? filas : filas.slice(0, 5);
  return (
    <>
      <ul className="divide-y viz-divisor">
        {visibles.map((p) => (
          <li key={p.conversacion_id} className="py-2 flex items-center justify-between gap-3 text-sm">
            <Link href={`/mensajes?conversacion=${p.conversacion_id}`} className="viz-tinta hover:underline truncate">
              {p.contacto}
            </Link>
            <span className="viz-tinta-2 text-xs whitespace-nowrap">{p.asignada_a === 'bot' ? '🤖' : `👤 ${p.asignada_a}`}</span>
            <span className={`text-xs font-medium whitespace-nowrap ${p.horas_esperando >= 24 ? 'viz-txt-malo' : 'viz-tinta'}`}>
              {p.horas_esperando} h
            </span>
          </li>
        ))}
      </ul>
      {filas.length > 5 && (
        <button type="button" onClick={() => setTodas((v) => !v)} className="mt-2 text-xs viz-tinta-2 hover:underline">
          {todas ? 'Ver menos' : `Ver las ${filas.length}`}
        </button>
      )}
    </>
  );
}

function VistaReporte({ r }: { r: Detalle }) {
  if (r.html) {
    return (
      <div className="bg-white border border-gloma-rose rounded-xl overflow-hidden">
        <iframe
          title={r.titulo || 'Reporte'}
          srcDoc={r.html}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          className="w-full h-[78vh] border-0"
        />
      </div>
    );
  }
  if (r.estado === 'pendiente') {
    return (
      <div className="viz-tarjeta rounded-xl p-8 text-center">
        <p className="text-lg font-heading font-bold viz-tinta">En la cola</p>
        <p className="text-sm viz-tinta-2 mt-1">Se genera en el próximo turno del cron (cada hora).</p>
      </div>
    );
  }
  if (r.estado === 'error' || !r.datos) {
    return <div className="viz-tarjeta rounded-xl p-8 text-center viz-txt-malo">{r.error || 'No se pudo generar el reporte.'}</div>;
  }
  const d = r.datos;
  const t = d.tendencia ?? [];
  const etiquetas = t.map((x) => fechaCalendario(x.semana).replace(/ de \d{4}$/, ''));
  return (
    <div className="viz space-y-4">
      {d.alertas && <Alertas alertas={d.alertas} />}

      <div className="grid grid-cols-2 xl:grid-cols-4 gap-3">
        <Kpi valor={num(d.conversaciones_activas)} label="Conversaciones" actual={d.conversaciones_activas}
          anterior={d.semana_anterior.conversaciones_activas}
          serie={t.length ? t.map((x) => x.conversaciones_activas) : undefined} etiquetas={etiquetas} />
        <Kpi valor={duracion(d.primera_respuesta_mediana_min)}
          label="Primera respuesta (mediana)" />
        <Kpi valor={num(d.conversaciones_sin_responder)} label="Sin responder al cierre" />
        <Kpi valor={num(d.ventas)} label={d.ventas ? `Ventas · ${cop(d.ventas_valor_cop)}` : 'Ventas'} />
      </div>

      <div className="grid lg:grid-cols-2 gap-4">
        {d.embudo && <Seccion titulo="Del primer mensaje a la venta"><Embudo etapas={d.embudo} /></Seccion>}
        {d.distribucion_respuesta && (
          <Seccion titulo="Qué tan rápido se respondió">
            <DistribucionRespuesta tramos={d.distribucion_respuesta} mediana={d.primera_respuesta_mediana_min} />
          </Seccion>
        )}
      </div>

      {d.mapa_calor && <Seccion titulo="Cuándo escriben los clientes"><MapaCalor celdas={d.mapa_calor} /></Seccion>}

      <div className="grid lg:grid-cols-3 gap-4">
        <Seccion titulo="Mensajes por día"><BarrasPorDia dias={d.por_dia} /></Seccion>
        <Seccion titulo="Quién las atendió">
          {d.por_asignacion.length ? <Asignacion filas={d.por_asignacion} /> : <p className="text-sm viz-tinta-2">Sin conversaciones.</p>}
        </Seccion>
        <Seccion titulo={`Esperando respuesta (${d.pendientes.length})`}><Pendientes filas={d.pendientes} /></Seccion>
      </div>

      <p className="text-xs viz-tinta-2">Generado el {fechaHoraCorta(r.generado_at)}</p>
    </div>
  );
}

export default function ReportesPage() {
  const [access, setAccess] = useState<'loading' | 'allowed' | 'denied' | 'error'>('loading');
  const [cuentas, setCuentas] = useState<Cuenta[]>([]);
  const [cuenta, setCuenta] = useState<number | null>(null);
  const [lista, setLista] = useState<Resumen[] | null>(null);
  const [elegido, setElegido] = useState<number | null>(null);
  const [detalle, setDetalle] = useState<Detalle | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let vivo = true;
    authedFetch<{ allowed: boolean }>('/reportes-semanales/access')
      .then((r) => vivo && setAccess(r.allowed ? 'allowed' : 'denied'))
      .catch(() => vivo && setAccess('error'));
    return () => {
      vivo = false;
    };
  }, []);

  useEffect(() => {
    if (access !== 'allowed') return;
    authedFetch<Cuenta[]>('/reportes-semanales/cuentas')
      .then((c) => {
        setCuentas(c);
        setCuenta(c[0]?.team_id ?? null);
      })
      .catch((e) => setError(e instanceof Error ? e.message : 'No pudimos cargar las cuentas.'));
  }, [access]);

  const cargarLista = useCallback(async (teamId: number) => {
    setError(null);
    setLista(null);
    setElegido(null);
    setDetalle(null);
    try {
      const filas = await authedFetch<Resumen[]>(`/reportes-semanales?team_id=${teamId}`);
      setLista(filas);
      setElegido(filas[0]?.id ?? null);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No pudimos cargar los reportes.');
    }
  }, []);

  useEffect(() => {
    if (cuenta !== null) void cargarLista(cuenta);
  }, [cuenta, cargarLista]);

  useEffect(() => {
    if (elegido === null) return;
    let vivo = true;
    setDetalle(null);
    authedFetch<Detalle>(`/reportes-semanales/${elegido}`)
      .then((d) => vivo && setDetalle(d))
      .catch((e) => vivo && setError(e instanceof Error ? e.message : 'No pudimos cargar el reporte.'));
    return () => {
      vivo = false;
    };
  }, [elegido]);

  return (
    <Layout variant="fullscreen">
      <div className="flex-1 overflow-auto p-8 font-body">
        <header className="mb-6 flex items-start justify-between gap-4 flex-wrap">
          <div>
          <h1 className="text-3xl font-heading font-bold text-gloma-brown">Reporte semanal de conversaciones</h1>
          <p className="text-sm text-gloma-brown-light mt-1">
            Cada lunes, la semana anterior en gráficos: cuántos escribieron, qué tan rápido se les respondió y quién
            quedó esperando.
          </p>
          </div>
          {cuentas.length > 1 && (
            <label className="text-sm text-gloma-brown">
              Cuenta{' '}
              <select
                value={cuenta ?? ''}
                onChange={(e) => setCuenta(Number(e.target.value))}
                className="ml-1 border border-gloma-rose rounded-lg px-2 py-1.5 text-sm bg-white"
              >
                {cuentas.map((c) => (
                  <option key={c.team_id} value={c.team_id}>
                    {c.nombre}
                    {c.propia ? ' (tu cuenta)' : ''}
                  </option>
                ))}
              </select>
            </label>
          )}
        </header>

        {access === 'loading' && <p className="text-gloma-brown-light">Cargando…</p>}
        {access === 'denied' && (
          <p className="text-gloma-brown">Este módulo lo ve el administrador de la cuenta.</p>
        )}
        {access === 'error' && <p className="text-red-700">No pudimos verificar el acceso. Intenta de nuevo.</p>}
        {error && <p className="text-red-700 mb-4">{error}</p>}

        {access === 'allowed' && lista && lista.length === 0 && (
          <div className="bg-white border border-gloma-rose rounded-xl p-8 text-center text-gloma-brown">
            Todavía no hay reportes de esta cuenta. El primero se arma el próximo lunes.
          </div>
        )}

        {access === 'allowed' && lista && lista.length > 0 && (
          <div className="flex gap-6 items-start flex-col lg:flex-row">
            <aside className="w-full lg:w-72 shrink-0 bg-white border border-gloma-rose rounded-xl p-2">
              {lista.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => setElegido(r.id)}
                  className={`w-full text-left rounded-lg px-3 py-2 transition-colors ${
                    elegido === r.id ? 'bg-gloma-soft-mint' : 'hover:bg-gloma-cream'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-medium text-gloma-brown">
                      {r.titulo || `Semana del ${fechaCalendario(r.semana_inicio).replace(/ de \d{4}$/, '')}`}
                    </span>
                    <span
                      className={`text-[11px] px-2 py-0.5 rounded-full whitespace-nowrap ${
                        r.origen === 'manual' ? 'bg-gloma-cream text-gloma-brown border border-gloma-rose' : ESTADO[r.estado].clase
                      }`}
                    >
                      {r.origen === 'manual' ? 'Análisis' : ESTADO[r.estado].label}
                    </span>
                  </div>
                  {r.origen === 'manual' && (
                    <p className="text-xs text-gloma-brown-light mt-0.5">{rangoSemana(r)}</p>
                  )}
                  {r.estado === 'listo' && r.origen === 'automatico' && (
                    <p className="text-xs text-gloma-brown-light mt-0.5">
                      {r.conversaciones_activas ?? 0} conversaciones · {r.conversaciones_sin_responder ?? 0} sin responder
                    </p>
                  )}
                </button>
              ))}
            </aside>
            <div className="flex-1 min-w-0 w-full">
              {detalle ? (
                <>
                  <h2 className="text-lg font-heading font-bold text-gloma-brown mb-3">
                    {detalle.titulo ? `${detalle.titulo} · ` : ''}
                    {rangoSemana(detalle)}
                  </h2>
                  <VistaReporte r={detalle} />
                </>
              ) : (
                <p className="text-gloma-brown-light">Cargando…</p>
              )}
            </div>
          </div>
        )}
      </div>
    </Layout>
  );
}
