import { useCallback, useEffect, useMemo, useState } from 'react';
import { authedFetch } from '../../lib/api';
import { fechaHoraCorta } from '../../lib/fechas';

/**
 * Administrar anuncios: activar, pausar, archivar y cambiar presupuesto.
 *
 * Mueve dinero real, así que todo pasa por una confirmación que muestra el
 * antes → después, y cada confirmación lleva su `Idempotency-Key` (un UUID por
 * ventana abierta): si el clic se repite o el navegador reintenta, el backend
 * devuelve la misma acción en vez de aplicarla dos veces. Los límites (±50 %,
 * 2× en 24 h, 15 min entre subidas, techo por moneda) los hace cumplir el
 * backend; aquí solo se muestran para no llevar al usuario a un error.
 *
 * El dinero viaja en la unidad de Meta (`offset`): con COP es igual a pesos.
 */

export type Objeto = {
  nivel: 'campaign' | 'adset' | 'ad';
  objeto_id: string;
  nombre: string | null;
  estado: string | null;
  estado_efectivo: string | null;
  presupuesto_diario: number | null;
  presupuesto_total: number | null;
  es_ejemplo: boolean;
  hijos: Objeto[];
};

export type Estructura = {
  moneda: string | null;
  offset: number | null;
  techo: number | null;
  permite_escritura: boolean;
  puede_editar: boolean;
  campanas: Objeto[];
};

type Accion = {
  id: number;
  creado_at: string;
  user_correo: string | null;
  nivel: string;
  objeto_nombre: string | null;
  accion: string;
  antes: Record<string, unknown> | null;
  solicitado: Record<string, unknown> | null;
  despues: Record<string, unknown> | null;
  resultado: string;
  error: string | null;
};

export type Pedido =
  | { tipo: 'estado'; objeto: Objeto; estado: 'ACTIVE' | 'PAUSED' | 'ARCHIVED' }
  | { tipo: 'presupuesto'; objeto: Objeto; factor?: number };

const NIVEL: Record<Objeto['nivel'], string> = { campaign: 'Campaña', adset: 'Conjunto', ad: 'Anuncio' };
const ESTADO: Record<string, { txt: string; clase: string }> = {
  ACTIVE: { txt: 'Activo', clase: 'viz-alerta-bueno' },
  PAUSED: { txt: 'Pausado', clase: 'viz-alerta-aviso' },
  ARCHIVED: { txt: 'Archivado', clase: 'viz-chip' },
  DELETED: { txt: 'Borrado', clase: 'viz-chip' },
};
const VERBO: Record<string, string> = {
  activar: 'Activó', pausar: 'Pausó', archivar: 'Archivó', presupuesto: 'Cambió el presupuesto de',
};

function nuevaLlave(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
}

function contarHijos(o: Objeto): number {
  return o.hijos.reduce((n, h) => n + 1 + contarHijos(h), 0);
}

export function buscarObjeto(campanas: Objeto[], id: string): { objeto: Objeto; padre: Objeto | null } | null {
  const pila: { o: Objeto; padre: Objeto | null }[] = campanas.map((o) => ({ o, padre: null }));
  while (pila.length) {
    const { o, padre } = pila.pop()!;
    if (o.objeto_id === id) return { objeto: o, padre };
    o.hijos.forEach((h) => pila.push({ o: h, padre: o }));
  }
  return null;
}

function useDinero(est: Estructura | null) {
  return useMemo(() => {
    const off = est?.offset || 1;
    const moneda = est?.moneda || 'COP';
    const fmt = (unidades: number | null | undefined) => {
      if (unidades === null || unidades === undefined) return '—';
      try {
        return new Intl.NumberFormat('es-CO', {
          style: 'currency', currency: moneda, maximumFractionDigits: off === 1 ? 0 : 2,
        }).format(unidades / off);
      } catch {
        return String(unidades / off);
      }
    };
    return { off, fmt };
  }, [est]);
}

/* ------------------------------------------------------------------------ */
/* Confirmación                                                               */
/* ------------------------------------------------------------------------ */

function Confirmar({
  pedido, est, onCerrar, onHecho,
}: {
  pedido: Pedido;
  est: Estructura;
  onCerrar: () => void;
  onHecho: (msg: string) => void;
}) {
  const { off, fmt } = useDinero(est);
  const [llave] = useState(nuevaLlave);
  const [enviando, setEnviando] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const o = pedido.objeto;
  const actual = o.presupuesto_diario ?? 0;
  const [pesos, setPesos] = useState(() =>
    pedido.tipo === 'presupuesto' ? Math.round((actual * (pedido.factor ?? 1)) / off) : 0,
  );
  const nuevo = Math.round(pesos * off);
  const cambio = actual ? Math.round(((nuevo - actual) / actual) * 100) : 0;
  const fueraDe50 = pedido.tipo === 'presupuesto' && Math.abs(cambio) > 50;
  const sobreTecho = pedido.tipo === 'presupuesto' && est.techo !== null && nuevo > est.techo;

  const confirmar = async () => {
    setEnviando(true);
    setError(null);
    try {
      const cuerpo =
        pedido.tipo === 'estado'
          ? { nivel: o.nivel, objeto_id: o.objeto_id, estado: pedido.estado }
          : { nivel: o.nivel, objeto_id: o.objeto_id, presupuesto_actual: actual, presupuesto_nuevo: nuevo };
      const r = await authedFetch<Accion>(`/meta-ads/acciones/${pedido.tipo}`, {
        method: 'POST',
        body: JSON.stringify(cuerpo),
        headers: { 'Idempotency-Key': llave },
      });
      if (r.resultado === 'error') throw new Error(r.error || 'Meta no aceptó el cambio.');
      const extra = r.resultado === 'simulado' ? ' (simulado: es un dato de ejemplo)' : '';
      onHecho(
        r.resultado === 'desconocido' || r.resultado === 'pendiente'
          ? 'Meta no respondió a tiempo. Revisa el estado: puede que sí se haya aplicado.'
          : `Listo${extra}.`,
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo aplicar el cambio.');
      setEnviando(false);
    }
  };

  let titulo = '';
  let detalle: React.ReactNode = null;
  if (pedido.tipo === 'estado') {
    titulo = { ACTIVE: 'Activar', PAUSED: 'Pausar', ARCHIVED: 'Archivar' }[pedido.estado];
    detalle =
      pedido.estado === 'ACTIVE' ? (
        <p>Vuelve a gastar desde ya{o.presupuesto_diario ? <> con un presupuesto de <strong>{fmt(o.presupuesto_diario)}/día</strong></> : ''}.</p>
      ) : pedido.estado === 'PAUSED' ? (
        <p>Deja de mostrarse y de gastar. Lo puedes volver a activar cuando quieras.</p>
      ) : (
        <p>
          <strong>No se puede deshacer:</strong> un objeto archivado no se vuelve a activar
          {o.nivel !== 'ad' && contarHijos(o) > 0 ? <>. También se archivan sus <strong>{contarHijos(o)}</strong> conjuntos y anuncios</> : ''}.
        </p>
      );
  } else {
    titulo = 'Cambiar presupuesto diario';
    detalle = (
      <div className="space-y-3">
        <div className="flex items-center gap-2 flex-wrap">
          {[-0.2, -0.1, 0.1, 0.2, 0.5].map((f) => (
            <button key={f} type="button" onClick={() => setPesos(Math.round((actual * (1 + f)) / off))}
              className="text-xs px-2 py-1 rounded-lg border border-gloma-rose text-gloma-brown hover:border-gloma-brown">
              {f > 0 ? '+' : ''}{Math.round(f * 100)} %
            </button>
          ))}
        </div>
        <label className="block text-sm text-gloma-brown">
          Nuevo presupuesto diario ({est.moneda})
          <input type="number" min={1} step={off === 1 ? 1000 : 1} value={pesos}
            onChange={(e) => setPesos(Number(e.target.value))}
            className="mt-1 w-full border border-gloma-rose rounded-lg px-3 py-2 text-sm" />
        </label>
        <p className="text-sm">
          {fmt(actual)} → <strong>{fmt(nuevo)}</strong>{' '}
          <span className={cambio > 0 ? 'viz-txt-malo' : 'viz-txt-bueno'}>({cambio > 0 ? '+' : ''}{cambio} %)</span>
        </p>
        <p className="text-xs text-gloma-brown-light">
          Máximo ±50 % por cambio, el doble en 24 h y 15 min entre subidas. Techo diario: {fmt(est.techo)}.
        </p>
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4" role="dialog" aria-modal="true">
      <div className="bg-white rounded-xl border border-gloma-rose w-full max-w-md p-5 space-y-3 text-gloma-brown">
        <p className="text-xs text-gloma-brown-light">{NIVEL[o.nivel]}{o.es_ejemplo ? ' · ejemplo (simulado)' : ''}</p>
        <h3 className="font-heading font-bold text-lg">{titulo}</h3>
        <p className="font-medium">{o.nombre || o.objeto_id}</p>
        <div className="text-sm">{detalle}</div>
        {error && <p className="text-sm text-red-700">{error}</p>}
        <div className="flex justify-end gap-2 pt-2">
          <button type="button" onClick={onCerrar} disabled={enviando}
            className="text-sm px-3 py-1.5 rounded-lg border border-gloma-rose text-gloma-brown">Cancelar</button>
          <button type="button" onClick={() => void confirmar()}
            disabled={enviando || fueraDe50 || sobreTecho || (pedido.tipo === 'presupuesto' && (nuevo <= 0 || nuevo === actual))}
            className={`text-sm px-3 py-1.5 rounded-lg text-white disabled:opacity-50 ${
              pedido.tipo === 'estado' && pedido.estado === 'ARCHIVED' ? 'bg-red-600 hover:bg-red-700' : 'bg-gloma-brown hover:bg-gloma-brown-dark'
            }`}>
            {enviando ? 'Aplicando…' : `Confirmar${o.es_ejemplo ? ' (simulado)' : ''}`}
          </button>
        </div>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Árbol                                                                       */
/* ------------------------------------------------------------------------ */

function Fila({ o, nivel, est, editable, pedir }: {
  o: Objeto; nivel: number; est: Estructura; editable: boolean; pedir: (p: Pedido) => void;
}) {
  const { fmt } = useDinero(est);
  const e = ESTADO[o.estado || ''] || { txt: o.estado || '—', clase: 'viz-chip' };
  const archivado = o.estado === 'ARCHIVED' || o.estado === 'DELETED';
  const btn = 'text-xs px-2 py-1 rounded-lg border border-gloma-rose text-gloma-brown hover:border-gloma-brown disabled:opacity-40';
  return (
    <>
      <tr className="border-t border-gloma-rose-soft">
        <td className="py-2 pr-2" style={{ paddingLeft: `${nivel * 20}px` }}>
          <div className="text-sm text-gloma-brown">{o.nombre || o.objeto_id}</div>
          <div className="text-[11px] text-gloma-brown-light">{NIVEL[o.nivel]}</div>
        </td>
        <td className="py-2 px-2"><span className={`viz-alerta ${e.clase} text-[11px] px-2 py-0.5 rounded-full`}>{e.txt}</span></td>
        <td className="py-2 px-2 text-sm text-right text-gloma-brown whitespace-nowrap">
          {o.presupuesto_diario ? `${fmt(o.presupuesto_diario)}/día` : o.presupuesto_total ? 'Total' : ''}
        </td>
        <td className="py-2 pl-2">
          {editable && !archivado && (
            <div className="flex gap-1 justify-end flex-wrap">
              {o.presupuesto_diario ? (
                <>
                  <button type="button" className={btn} onClick={() => pedir({ tipo: 'presupuesto', objeto: o, factor: 0.8 })} title="Bajar 20 %">−</button>
                  <button type="button" className={btn} onClick={() => pedir({ tipo: 'presupuesto', objeto: o, factor: 1.2 })} title="Subir 20 %">+</button>
                </>
              ) : null}
              {o.estado === 'ACTIVE' ? (
                <button type="button" className={btn} onClick={() => pedir({ tipo: 'estado', objeto: o, estado: 'PAUSED' })}>Pausar</button>
              ) : (
                <button type="button" className={btn} onClick={() => pedir({ tipo: 'estado', objeto: o, estado: 'ACTIVE' })}>Activar</button>
              )}
              <button type="button" className={btn} onClick={() => pedir({ tipo: 'estado', objeto: o, estado: 'ARCHIVED' })}>Archivar</button>
            </div>
          )}
        </td>
      </tr>
      {o.hijos.map((h) => <Fila key={h.objeto_id} o={h} nivel={nivel + 1} est={est} editable={editable} pedir={pedir} />)}
    </>
  );
}

export default function Administrar({
  pedidoExterno, onPedidoAtendido, onCambio,
}: {
  /** Una tarjeta de «Qué hacer» puede abrir la confirmación directamente. */
  pedidoExterno: Pedido | null;
  onPedidoAtendido: () => void;
  onCambio: (est: Estructura) => void;
}) {
  const [est, setEst] = useState<Estructura | null>(null);
  const [historial, setHistorial] = useState<Accion[]>([]);
  const [pedido, setPedido] = useState<Pedido | null>(null);
  const [aviso, setAviso] = useState<string | null>(null);
  const { fmt } = useDinero(est);

  const cargar = useCallback(async () => {
    const [e, h] = await Promise.all([
      authedFetch<Estructura>('/meta-ads/objetos'),
      authedFetch<Accion[]>('/meta-ads/acciones'),
    ]);
    setEst(e);
    setHistorial(h);
    onCambio(e);
  }, [onCambio]);

  useEffect(() => {
    void cargar().catch(() => setAviso('No pudimos cargar las campañas.'));
  }, [cargar]);

  useEffect(() => {
    if (pedidoExterno) {
      setPedido(pedidoExterno);
      onPedidoAtendido();
    }
  }, [pedidoExterno, onPedidoAtendido]);

  if (!est) return null;
  const editable = est.puede_editar && est.permite_escritura;
  const describir = (a: Accion) => {
    if (a.accion === 'presupuesto') {
      const antes = (a.antes?.presupuesto_diario as number) ?? null;
      const despues = ((a.despues ?? a.solicitado)?.presupuesto_diario as number) ?? null;
      return `${fmt(antes)} → ${fmt(despues)}`;
    }
    return `${(a.antes?.estado as string) ?? '—'} → ${((a.despues?.estado ?? a.solicitado?.estado) as string) ?? '—'}`;
  };

  return (
    <section className="space-y-4">
      <div className="bg-white border border-gloma-rose rounded-xl p-5">
        <div className="flex items-start justify-between gap-3 flex-wrap mb-3">
          <div>
            <h3 className="font-heading font-bold text-gloma-brown">Administrar anuncios</h3>
            <p className="text-xs text-gloma-brown-light">Activar, pausar, archivar y ajustar el presupuesto diario. Cada cambio pide confirmación y queda en el historial.</p>
          </div>
          <button type="button" onClick={() => void cargar()} className="text-xs px-2 py-1 rounded-lg border border-gloma-rose text-gloma-brown">Recargar</button>
        </div>
        {!est.permite_escritura && (
          <p className="text-sm mb-3 rounded-lg px-3 py-2 bg-amber-50 border border-amber-200 text-amber-900">
            El token conectado solo puede leer. Para hacer cambios, conecta uno con permiso <code>ads_management</code>.
          </p>
        )}
        {est.permite_escritura && !est.puede_editar && (
          <p className="text-sm mb-3 text-gloma-brown-light">Solo el administrador de la cuenta puede hacer cambios.</p>
        )}
        {aviso && <p className="text-sm mb-3 text-gloma-brown">{aviso}</p>}
        {est.campanas.length === 0 ? (
          <p className="text-sm text-gloma-brown-light">La cuenta publicitaria no tiene campañas todavía.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[680px]">
              <thead>
                <tr className="text-xs text-gloma-brown-light text-left">
                  <th className="pb-2 font-medium">Campaña / conjunto / anuncio</th>
                  <th className="pb-2 px-2 font-medium">Estado</th>
                  <th className="pb-2 px-2 font-medium text-right">Presupuesto</th>
                  <th className="pb-2 pl-2 font-medium text-right">Acciones</th>
                </tr>
              </thead>
              <tbody>
                {est.campanas.map((c) => <Fila key={c.objeto_id} o={c} nivel={0} est={est} editable={editable} pedir={setPedido} />)}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {historial.length > 0 && (
        <div className="bg-white border border-gloma-rose rounded-xl p-5">
          <h3 className="font-heading font-bold text-gloma-brown mb-3">Historial de cambios</h3>
          <ul className="divide-y divide-gloma-rose-soft">
            {historial.map((a) => (
              <li key={a.id} className="py-2 text-sm flex flex-wrap gap-x-3 gap-y-1 items-baseline text-gloma-brown">
                <span className="text-xs text-gloma-brown-light w-36">{fechaHoraCorta(a.creado_at)}</span>
                <span className="flex-1 min-w-[200px]">
                  {VERBO[a.accion] || a.accion} <strong>{a.objeto_nombre}</strong> · {describir(a)}
                </span>
                <span className="text-xs text-gloma-brown-light">{a.user_correo}</span>
                <span className={`text-[11px] px-2 py-0.5 rounded-full viz-alerta ${
                  a.resultado === 'ok' ? 'viz-alerta-bueno' : a.resultado === 'error' ? 'viz-alerta-malo' : 'viz-alerta-aviso'
                }`} title={a.error || ''}>{a.resultado}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {pedido && (
        <Confirmar
          pedido={pedido}
          est={est}
          onCerrar={() => setPedido(null)}
          onHecho={(msg) => {
            setPedido(null);
            setAviso(msg);
            void cargar();
          }}
        />
      )}
    </section>
  );
}
