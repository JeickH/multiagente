import { useCallback, useEffect, useState } from 'react';
import Layout from '../components/Layout';
import { ApiError, authedFetch } from '../lib/api';
import { fechaCalendario, fechaHoraCorta } from '../lib/fechas';
import Administrar, { Estructura, Pedido, buscarObjeto } from '../components/anuncios/Administrar';

/**
 * Anuncios de Meta — el reporte diario de las métricas de cada campaña.
 *
 * Por ahora solo la cuenta de Gloma (el backend `/meta-ads` responde 403 a
 * cualquier otra). Un cron trae cada mañana las métricas por anuncio de los
 * últimos días; aquí se escoge el día y se ve por campaña.
 *
 * El token de Meta se escribe una vez en el formulario y el backend lo guarda
 * cifrado: nunca vuelve a la pantalla (ni enmascarado).
 */

type Conexion = {
  conectada: boolean;
  ad_account_id: string | null;
  nombre_cuenta: string | null;
  moneda: string | null;
  activo: boolean;
  ultima_sincronizacion_at: string | null;
  ultimo_error: string | null;
  puede_editar: boolean;
};

type Metricas = {
  impresiones: number;
  alcance: number;
  clics: number;
  clics_enlace: number;
  gasto: number;
  conversaciones: number;
  ctr: number | null;
  cpc: number | null;
  cpm: number | null;
  costo_por_conversacion: number | null;
};

type Anuncio = Metricas & { ad_id: string; nombre: string | null; conjunto: string | null };
type Campana = Metricas & { campaign_id: string; nombre: string | null; anuncios: Anuncio[] };
type Dia = { fecha: string; gasto: number; impresiones: number; clics: number; conversaciones: number };

type Recomendacion = {
  ad_id: string;
  anuncio: string;
  campana: string | null;
  accion: 'pausar' | 'escalar' | 'renovar' | 'revisar';
  motivo: string;
};

// Qué haría un trafficker con cada anuncio. El tono usa los colores de
// estado (siempre con ícono + texto, nunca solo color).
const ACCION: Record<Recomendacion['accion'], { titulo: string; icono: string; tono: string }> = {
  pausar: { titulo: 'Pausar', icono: '⏸', tono: 'malo' },
  escalar: { titulo: 'Subir presupuesto', icono: '↑', tono: 'bueno' },
  renovar: { titulo: 'Cambiar el creativo', icono: '↻', tono: 'aviso' },
  revisar: { titulo: 'Revisar texto o imagen', icono: '✎', tono: 'aviso' },
};

function QueHacer({ recos, accionDe, pedir }: {
  recos: Recomendacion[];
  accionDe: (r: Recomendacion) => Pedido | null;
  pedir: (p: Pedido) => void;
}) {
  if (!recos.length) return null;
  return (
    <section className="viz">
      <h3 className="font-heading font-bold text-gloma-brown mb-1">Qué hacer esta semana</h3>
      <p className="text-xs text-gloma-brown-light mb-3">
        Sale de los últimos 7 días de cada anuncio comparado con el promedio de la cuenta.
      </p>
      <ul className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        {recos.map((r) => {
          const a = ACCION[r.accion];
          return (
            <li key={r.ad_id + r.accion} className={`viz-alerta viz-alerta-${a.tono} rounded-xl p-4`}>
              <p className="text-sm font-semibold flex items-center gap-2">
                <span aria-hidden className="w-6 h-6 rounded-full flex items-center justify-center text-xs viz-chip">{a.icono}</span>
                {a.titulo}
              </p>
              <p className="text-sm mt-2 font-medium truncate" title={r.anuncio}>{r.anuncio}</p>
              {r.campana && <p className="text-xs viz-tinta-2 truncate">{r.campana}</p>}
              <p className="text-xs mt-2">{r.motivo}</p>
              {accionDe(r) && (
                <button type="button" onClick={() => pedir(accionDe(r)!)}
                  className="mt-3 text-xs px-3 py-1.5 rounded-lg viz-chip hover:opacity-80">
                  {r.accion === 'pausar' ? 'Pausar este anuncio' : 'Subir 20 % su conjunto'}
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

type Reporte = {
  fecha: string | null;
  moneda: string | null;
  totales: Metricas;
  campanas: Campana[];
  tendencia: Dia[];
  fechas_con_datos: string[];
  parcial?: boolean;
  recomendaciones: Recomendacion[];
  es_ejemplo: boolean;
};

const num = (n: number) => new Intl.NumberFormat('es-CO').format(n);

function dinero(n: number | null, moneda: string | null): string {
  if (n === null) return '—';
  try {
    return new Intl.NumberFormat('es-CO', {
      style: 'currency',
      currency: moneda || 'COP',
      maximumFractionDigits: moneda === 'USD' ? 2 : 0,
    }).format(n);
  } catch {
    return num(n);
  }
}

function FormConexion({ conexion, onGuardada }: { conexion: Conexion; onGuardada: () => void }) {
  const [cuenta, setCuenta] = useState(conexion.ad_account_id ?? '');
  const [token, setToken] = useState('');
  const [guardando, setGuardando] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const guardar = async (e: React.FormEvent) => {
    e.preventDefault();
    setGuardando(true);
    setError(null);
    try {
      await authedFetch('/meta-ads/conexion', {
        method: 'PUT',
        body: JSON.stringify({ ad_account_id: cuenta.trim(), access_token: token.trim() }),
      });
      setToken('');
      onGuardada();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'No se pudo conectar la cuenta.');
    } finally {
      setGuardando(false);
    }
  };

  return (
    <form onSubmit={guardar} className="bg-white border border-gloma-rose rounded-xl p-5 space-y-3 max-w-xl">
      <h3 className="font-heading font-bold text-gloma-brown">
        {conexion.conectada ? 'Cambiar la cuenta publicitaria' : 'Conectar la cuenta publicitaria'}
      </h3>
      <p className="text-xs text-gloma-brown-light">
        El id está en el Administrador de anuncios (empieza por <code>act_</code>). El token es de un usuario del
        sistema del Business Manager con permiso <code>ads_read</code>. Se guarda cifrado y no se vuelve a mostrar.
      </p>
      <label className="block text-sm text-gloma-brown">
        Id de la cuenta publicitaria
        <input
          value={cuenta}
          onChange={(e) => setCuenta(e.target.value)}
          placeholder="act_1234567890"
          required
          className="mt-1 w-full border border-gloma-rose rounded-lg px-3 py-2 text-sm"
        />
      </label>
      <label className="block text-sm text-gloma-brown">
        Token de acceso
        <input
          type="password"
          value={token}
          onChange={(e) => setToken(e.target.value)}
          autoComplete="new-password"
          spellCheck={false}
          required
          className="mt-1 w-full border border-gloma-rose rounded-lg px-3 py-2 text-sm"
        />
      </label>
      {error && <p className="text-sm text-red-700">{error}</p>}
      <button
        type="submit"
        disabled={guardando}
        className="text-sm px-4 py-2 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark disabled:opacity-50"
      >
        {guardando ? 'Verificando con Meta…' : 'Guardar'}
      </button>
    </form>
  );
}

function Fila({ nombre, sub, m, moneda, fuerte }: { nombre: string; sub?: string | null; m: Metricas; moneda: string | null; fuerte?: boolean }) {
  return (
    <tr className={`border-t border-gloma-rose-soft text-gloma-brown ${fuerte ? 'font-semibold bg-gloma-cream' : ''}`}>
      <td className={`py-2 pr-3 ${fuerte ? '' : 'pl-5'}`}>
        <div className="truncate max-w-[280px]" title={nombre}>{nombre}</div>
        {sub && <div className="text-xs text-gloma-brown-light font-normal truncate max-w-[280px]">{sub}</div>}
      </td>
      <td className="py-2 px-2 text-right">{dinero(m.gasto, moneda)}</td>
      <td className="py-2 px-2 text-right">{num(m.impresiones)}</td>
      <td className="py-2 px-2 text-right">{num(m.clics)}</td>
      <td className="py-2 px-2 text-right">{m.ctr === null ? '—' : `${m.ctr}%`}</td>
      <td className="py-2 px-2 text-right">{dinero(m.cpc, moneda)}</td>
      <td className="py-2 px-2 text-right">{num(m.conversaciones)}</td>
      <td className="py-2 pl-2 text-right">{dinero(m.costo_por_conversacion, moneda)}</td>
    </tr>
  );
}

export default function AnunciosPage() {
  const [access, setAccess] = useState<'loading' | 'allowed' | 'denied' | 'error'>('loading');
  const [conexion, setConexion] = useState<Conexion | null>(null);
  const [reporte, setReporte] = useState<Reporte | null>(null);
  const [fecha, setFecha] = useState<string | null>(null);
  const [editando, setEditando] = useState(false);
  const [sincronizando, setSincronizando] = useState(false);
  const [aviso, setAviso] = useState<string | null>(null);
  const [estructura, setEstructura] = useState<Estructura | null>(null);
  const [pedido, setPedido] = useState<Pedido | null>(null);
  const [parcial, setParcial] = useState<Reporte | null>(null);
  const [cargandoParcial, setCargandoParcial] = useState(false);
  const atendido = useCallback(() => setPedido(null), []);
  const alCambiarEstructura = useCallback((e: Estructura) => setEstructura(e), []);

  // Tarjeta de «Qué hacer» → la acción concreta sobre la estructura viva.
  const accionDe = (r: Recomendacion): Pedido | null => {
    if (!estructura?.permite_escritura || !estructura.puede_editar) return null;
    const hallado = buscarObjeto(estructura.campanas, r.ad_id);
    if (!hallado || hallado.objeto.estado !== 'ACTIVE') return null;
    if (r.accion === 'pausar') return { tipo: 'estado', objeto: hallado.objeto, estado: 'PAUSED' };
    if (r.accion === 'escalar' && hallado.padre?.presupuesto_diario)
      return { tipo: 'presupuesto', objeto: hallado.padre, factor: 1.2 };
    return null;
  };

  const verParciales = async () => {
    if (parcial) {
      setParcial(null);
      return;
    }
    setCargandoParcial(true);
    try {
      setParcial(await authedFetch<Reporte>('/meta-ads/hoy'));
    } catch (e) {
      setAviso(e instanceof Error ? e.message : 'No pudimos traer los parciales de hoy.');
    } finally {
      setCargandoParcial(false);
    }
  };

  useEffect(() => {
    let vivo = true;
    authedFetch<{ allowed: boolean }>('/meta-ads/access')
      .then((r) => vivo && setAccess(r.allowed ? 'allowed' : 'denied'))
      .catch(() => vivo && setAccess('error'));
    return () => {
      vivo = false;
    };
  }, []);

  const cargar = useCallback(async (dia: string | null) => {
    try {
      const [c, r] = await Promise.all([
        authedFetch<Conexion>('/meta-ads/conexion'),
        authedFetch<Reporte>(`/meta-ads/reporte${dia ? `?fecha=${dia}` : ''}`),
      ]);
      setConexion(c);
      setReporte(r);
    } catch (e) {
      setAviso(e instanceof Error ? e.message : 'No pudimos cargar el reporte.');
    }
  }, []);

  useEffect(() => {
    if (access === 'allowed') void cargar(fecha);
  }, [access, fecha, cargar]);

  const sincronizar = async () => {
    setSincronizando(true);
    setAviso(null);
    try {
      const r = await authedFetch<{ filas: number }>('/meta-ads/sincronizar', { method: 'POST' });
      setAviso(`Listo: ${r.filas} filas actualizadas de los últimos 7 días.`);
      await cargar(fecha);
    } catch (e) {
      setAviso(e instanceof ApiError ? e.message : 'No se pudo sincronizar.');
    } finally {
      setSincronizando(false);
    }
  };

  const moneda = reporte?.moneda ?? conexion?.moneda ?? null;
  // Con «parciales de hoy» la vista muestra lo de hoy; si no, el día cerrado.
  const vista = parcial ?? reporte;
  const t = vista?.totales;
  const maxGasto = Math.max(1, ...(reporte?.tendencia ?? []).map((d) => d.gasto));

  return (
    <Layout variant="fullscreen">
      <div className="flex-1 overflow-auto p-8 font-body">
        <header className="mb-6 flex items-start justify-between gap-4 flex-wrap">
          <div>
            <h1 className="text-3xl font-heading font-bold text-gloma-brown">Anuncios de Meta</h1>
            <p className="text-sm text-gloma-brown-light mt-1">
              El reporte diario de cada campaña: cuánto se gastó, cuántos vieron y cuántos escribieron.
            </p>
          </div>
          {conexion?.conectada && conexion.puede_editar && (
            <div className="flex gap-2">
              <button
                type="button"
                onClick={() => void sincronizar()}
                disabled={sincronizando}
                className="text-sm px-3 py-1.5 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark disabled:opacity-50"
              >
                {sincronizando ? 'Trayendo de Meta…' : '↻ Actualizar ahora'}
              </button>
              <button
                type="button"
                onClick={() => setEditando((v) => !v)}
                className="text-sm px-3 py-1.5 rounded-lg border border-gloma-rose text-gloma-brown hover:border-gloma-brown"
              >
                {editando ? 'Cerrar' : 'Cambiar cuenta'}
              </button>
            </div>
          )}
        </header>

        {access === 'loading' && <p className="text-gloma-brown-light">Cargando…</p>}
        {access === 'denied' && <p className="text-gloma-brown">Este módulo todavía no está activo en tu cuenta.</p>}
        {access === 'error' && <p className="text-red-700">No pudimos verificar el acceso. Intenta de nuevo.</p>}
        {aviso && <p className="text-sm text-gloma-brown mb-4">{aviso}</p>}

        {access === 'allowed' && conexion && (
          <div className="space-y-6">
            {conexion.conectada && (
              <p className="text-xs text-gloma-brown-light">
                Cuenta <strong>{conexion.nombre_cuenta || `act_${conexion.ad_account_id}`}</strong>
                {conexion.moneda ? ` · ${conexion.moneda}` : ''} · última actualización{' '}
                {fechaHoraCorta(conexion.ultima_sincronizacion_at, 'nunca')}
                {conexion.ultimo_error && <span className="text-red-700"> · {conexion.ultimo_error}</span>}
              </p>
            )}

            {(!conexion.conectada || editando) &&
              (conexion.puede_editar ? (
                <FormConexion
                  conexion={conexion}
                  onGuardada={() => {
                    setEditando(false);
                    setAviso('Cuenta conectada. Las métricas llegan con la próxima actualización.');
                    void cargar(fecha);
                  }}
                />
              ) : (
                <p className="text-gloma-brown">El administrador de la cuenta todavía no ha conectado Meta.</p>
              ))}

            {conexion.conectada && reporte && reporte.fechas_con_datos.length === 0 && (
              <div className="bg-white border border-gloma-rose rounded-xl p-8 text-center text-gloma-brown">
                Aún no hay métricas. El cron las trae cada mañana; también puedes darle a «Actualizar ahora».
              </div>
            )}

            {conexion.conectada && reporte && (
              <div className="flex items-center gap-3 flex-wrap">
                {!parcial && reporte.fecha && (
                  <label className="text-sm text-gloma-brown">
                    Día{' '}
                    <select
                      value={reporte.fecha}
                      onChange={(e) => setFecha(e.target.value)}
                      className="ml-1 border border-gloma-rose rounded-lg px-2 py-1 text-sm"
                    >
                      {reporte.fechas_con_datos.map((f) => (
                        <option key={f} value={f}>
                          {fechaCalendario(f)}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                <button
                  type="button"
                  onClick={() => void verParciales()}
                  disabled={cargandoParcial}
                  className={`text-sm px-3 py-1.5 rounded-lg border transition-colors disabled:opacity-50 ${
                    parcial ? 'bg-gloma-brown text-white border-gloma-brown' : 'border-gloma-rose text-gloma-brown hover:border-gloma-brown'
                  }`}
                >
                  {cargandoParcial ? 'Trayendo de Meta…' : parcial ? 'Volver al día cerrado' : 'Ver parciales de hoy'}
                </button>
                <span className="text-xs text-gloma-brown-light">
                  {parcial
                    ? 'Lo que va de hoy, en vivo. El día completo se guarda solo a las 2:00 a. m.'
                    : 'Cada día a las 2:00 a. m. se guarda el día anterior de todas las cuentas.'}
                </span>
              </div>
            )}

            {vista && t && vista.fecha && (
              <>
                {vista.es_ejemplo && (
                  <p className="text-sm rounded-lg px-4 py-2 bg-amber-50 border border-amber-200 text-amber-900">
                    Estás viendo <strong>datos simulados</strong> (campañas «Ejemplo ·»). Se quitan con{' '}
                    <code>scripts/ejemplo_meta_ads.py --borrar</code>.
                  </p>
                )}
                {parcial && (
                  <p className="text-sm rounded-lg px-4 py-2 bg-amber-50 border border-amber-200 text-amber-900">
                    <strong>Parciales de hoy</strong> ({fechaCalendario(parcial.fecha)}): números que siguen cambiando; Meta
                    también ajusta la atribución durante el día.
                  </p>
                )}
                {parcial && parcial.campanas.length === 0 && (
                  <p className="text-sm text-gloma-brown-light">Hoy todavía no hay actividad en los anuncios.</p>
                )}

                <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
                  {[
                    { v: dinero(t.gasto, moneda), l: 'Gasto' },
                    { v: num(t.impresiones), l: 'Impresiones' },
                    { v: num(t.clics), l: `Clics · CTR ${t.ctr === null ? '—' : `${t.ctr}%`}` },
                    { v: num(t.conversaciones), l: 'Conversaciones iniciadas' },
                    { v: dinero(t.costo_por_conversacion, moneda), l: 'Costo por conversación' },
                  ].map((x) => (
                    <div key={x.l} className="bg-white border border-gloma-rose rounded-xl p-4">
                      <p className="text-2xl font-heading font-bold text-gloma-brown">{x.v}</p>
                      <p className="text-xs text-gloma-brown-light mt-0.5">{x.l}</p>
                    </div>
                  ))}
                </div>

                {!parcial && reporte && (
                  <QueHacer recos={reporte.recomendaciones ?? []} accionDe={accionDe} pedir={setPedido} />
                )}

                <section className="bg-white border border-gloma-rose rounded-xl p-5 overflow-x-auto">
                  <h3 className="font-heading font-bold text-gloma-brown mb-3">Por campaña y anuncio</h3>
                  <table className="w-full text-sm min-w-[760px]">
                    <thead>
                      <tr className="text-xs text-gloma-brown-light text-right">
                        <th className="pb-2 font-medium text-left">Campaña / anuncio</th>
                        <th className="pb-2 px-2 font-medium">Gasto</th>
                        <th className="pb-2 px-2 font-medium">Impresiones</th>
                        <th className="pb-2 px-2 font-medium">Clics</th>
                        <th className="pb-2 px-2 font-medium">CTR</th>
                        <th className="pb-2 px-2 font-medium">CPC</th>
                        <th className="pb-2 px-2 font-medium">Conversaciones</th>
                        <th className="pb-2 pl-2 font-medium">Costo/conv.</th>
                      </tr>
                    </thead>
                    <tbody>
                      {vista.campanas.map((c) => (
                        <CampanaFilas key={c.campaign_id} c={c} moneda={moneda} />
                      ))}
                    </tbody>
                  </table>
                </section>

                {!parcial && reporte && reporte.tendencia.length > 1 && (
                  <section className="bg-white border border-gloma-rose rounded-xl p-5">
                    <h3 className="font-heading font-bold text-gloma-brown mb-3">Gasto de los últimos 14 días</h3>
                    <div className="viz flex items-end gap-2 h-32">
                      {reporte.tendencia.map((d) => (
                        <div key={d.fecha} className="flex-1 flex flex-col items-center justify-end h-full">
                          <div
                            className="w-full max-w-[36px] rounded-t"
                            style={{
                              height: `${(d.gasto / maxGasto) * 100}%`,
                              minHeight: 2,
                              background: d.fecha === reporte.fecha ? 'var(--seq-6)' : 'var(--seq-3)',
                            }}
                            title={`${fechaCalendario(d.fecha)}: ${dinero(d.gasto, moneda)} · ${d.conversaciones} conversaciones`}
                          />
                          <span className="text-[10px] text-gloma-brown-light mt-1">{d.fecha.slice(8)}</span>
                        </div>
                      ))}
                    </div>
                  </section>
                )}
              </>
            )}

            {conexion.conectada && (
              <Administrar pedidoExterno={pedido} onPedidoAtendido={atendido} onCambio={alCambiarEstructura} />
            )}
          </div>
        )}
      </div>
    </Layout>
  );
}

function CampanaFilas({ c, moneda }: { c: Campana; moneda: string | null }) {
  return (
    <>
      <Fila nombre={c.nombre || c.campaign_id} m={c} moneda={moneda} fuerte />
      {c.anuncios.map((a) => (
        <Fila key={a.ad_id} nombre={a.nombre || a.ad_id} sub={a.conjunto} m={a} moneda={moneda} />
      ))}
    </>
  );
}
