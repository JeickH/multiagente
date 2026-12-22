/**
 * Gráficos del reporte semanal de conversaciones.
 *
 * Hechos a mano (HTML + SVG) para no sumar una librería por seis gráficos.
 * Los colores salen de variables CSS (`.viz` en `styles/globals.css`), con un
 * juego propio para el tema oscuro — validados con el chequeo de daltonismo:
 *   --serie-bot / --serie-asesora   identidad (bot frente a persona)
 *   --seq-*                         magnitud, un solo tono de claro a oscuro
 *   --estado-bueno / --estado-malo  reservados para alertas, siempre con ícono
 * El texto nunca va del color de la serie: usa la tinta de la página.
 * Cada marca tiene `title`, que es el tooltip al pasar el mouse.
 */

const num = (n: number) => new Intl.NumberFormat('es-CO').format(n);
const DIAS = ['Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb', 'Dom'];

/** Minutos legibles: «12 s» por debajo de un minuto, «4,5 min» encima. */
export function duracion(min: number | null): string {
  if (min === null) return '—';
  if (min < 1) return `${Math.round(min * 60)} s`;
  if (min < 120) return `${new Intl.NumberFormat('es-CO', { maximumFractionDigits: 1 }).format(min)} min`;
  return `${new Intl.NumberFormat('es-CO', { maximumFractionDigits: 1 }).format(min / 60)} h`;
}

export type Alerta = { tono: 'bueno' | 'malo' | 'neutro'; texto: string };

export function Alertas({ alertas }: { alertas: Alerta[] }) {
  if (!alertas.length) return null;
  return (
    <ul className="grid gap-2 md:grid-cols-3" aria-label="Lo más importante">
      {alertas.map((a) => (
        <li
          key={a.texto}
          className={`viz-alerta viz-alerta-${a.tono} rounded-xl px-4 py-3 text-sm flex gap-2 items-start`}
        >
          <span aria-hidden className="leading-5">{a.tono === 'malo' ? '⚠️' : a.tono === 'bueno' ? '✅' : 'ℹ️'}</span>
          <span>
            <span className="sr-only">{a.tono === 'malo' ? 'Atención: ' : a.tono === 'bueno' ? 'Bien: ' : ''}</span>
            {a.texto}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Línea mínima de las últimas semanas, sin ejes: muestra la forma, no el número. */
function Sparkline({ valores, etiquetas }: { valores: number[]; etiquetas: string[] }) {
  if (valores.length < 2) return null;
  const w = 120;
  const h = 32;
  const max = Math.max(1, ...valores);
  const x = (i: number) => 4 + (i * (w - 8)) / (valores.length - 1);
  const y = (v: number) => h - 4 - (v / max) * (h - 8);
  const puntos = valores.map((v, i) => `${x(i)},${y(v)}`).join(' ');
  const ult = valores.length - 1;
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-[120px] h-8" role="img" aria-label="Tendencia de 8 semanas">
      <polyline points={puntos} fill="none" stroke="var(--seq-5)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
      {valores.map((v, i) => (
        <circle key={i} cx={x(i)} cy={y(v)} r={i === ult ? 4 : 6} fill={i === ult ? 'var(--seq-6)' : 'transparent'}
          stroke={i === ult ? 'var(--viz-superficie)' : 'none'} strokeWidth="2">
          <title>{`Semana del ${etiquetas[i]}: ${num(v)}`}</title>
        </circle>
      ))}
    </svg>
  );
}

export function Kpi({
  valor, label, anterior, actual, serie, etiquetas, invertir = false,
}: {
  valor: string;
  label: string;
  anterior?: number;
  actual?: number;
  serie?: number[];
  etiquetas?: string[];
  /** Para métricas donde subir es malo (p. ej. sin responder). */
  invertir?: boolean;
}) {
  let delta: React.ReactNode = null;
  if (anterior !== undefined && actual !== undefined && anterior > 0) {
    const pct = Math.round(((actual - anterior) / anterior) * 100);
    const bueno = invertir ? pct < 0 : pct > 0;
    delta = pct === 0 ? (
      <span className="text-xs viz-tinta-2">= semana anterior</span>
    ) : (
      <span className={`text-xs font-medium ${bueno ? 'viz-txt-bueno' : 'viz-txt-malo'}`}>
        {pct > 0 ? '▲' : '▼'} {Math.abs(pct)}%
      </span>
    );
  }
  return (
    <div className="viz-tarjeta rounded-xl p-4 flex flex-col gap-1">
      <p className="text-xs viz-tinta-2">{label}</p>
      <div className="flex items-end justify-between gap-2">
        <p className="text-3xl font-heading font-bold viz-tinta leading-none">{valor}</p>
        {serie && etiquetas && <Sparkline valores={serie} etiquetas={etiquetas} />}
      </div>
      <div className="h-4">{delta}</div>
    </div>
  );
}

export function Embudo({ etapas }: { etapas: { etapa: string; valor: number }[] }) {
  const base = Math.max(1, etapas[0]?.valor ?? 0);
  return (
    <ol className="space-y-3">
      {etapas.map((e, i) => {
        const pct = Math.round((100 * e.valor) / base);
        return (
          <li key={e.etapa} title={`${e.etapa}: ${num(e.valor)} (${pct}%)`}>
            <div className="flex justify-between text-sm viz-tinta mb-1">
              <span>{e.etapa}</span>
              <span>
                <strong>{num(e.valor)}</strong>
                {i > 0 && <span className="viz-tinta-2"> · {pct}%</span>}
              </span>
            </div>
            <div className="h-3 rounded viz-pista">
              <div
                className="h-3 rounded"
                style={{ width: `${Math.max(pct, e.valor ? 2 : 0)}%`, background: `var(--seq-${6 - i})` }}
              />
            </div>
          </li>
        );
      })}
    </ol>
  );
}

export function DistribucionRespuesta({
  tramos, mediana,
}: {
  tramos: { rango: string; conversaciones: number }[];
  mediana: number | null;
}) {
  const max = Math.max(1, ...tramos.map((t) => t.conversaciones));
  return (
    <div>
      <p className="text-sm viz-tinta-2 mb-3">
        Mediana: <strong className="viz-tinta">{duracion(mediana)}</strong>
      </p>
      <ul className="space-y-2">
        {tramos.map((t) => {
          const sinResp = t.rango === 'Sin respuesta';
          return (
            <li key={t.rango} className="grid grid-cols-[118px_1fr_32px] items-center gap-2 text-sm" title={`${t.rango}: ${num(t.conversaciones)}`}>
              <span className="viz-tinta-2">{sinResp ? '⚠️ Sin respuesta' : t.rango}</span>
              <div className="h-3 rounded viz-pista">
                <div
                  className="h-3 rounded"
                  style={{
                    width: `${(100 * t.conversaciones) / max}%`,
                    minWidth: t.conversaciones ? 4 : 0,
                    background: sinResp ? 'var(--estado-malo)' : 'var(--seq-5)',
                  }}
                />
              </div>
              <span className="text-right viz-tinta">{num(t.conversaciones)}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function MapaCalor({ celdas }: { celdas: number[][] }) {
  const max = Math.max(1, ...celdas.flat());
  // 0 vacío; del 1 al 6 en la rampa secuencial.
  const paso = (v: number) => (v === 0 ? 0 : Math.min(6, 1 + Math.floor((5 * v) / max)));
  return (
    <div className="overflow-x-auto">
      <div className="min-w-[560px]">
        <div className="grid grid-cols-[36px_repeat(24,1fr)] gap-[2px] items-center">
          {celdas.map((fila, d) => (
            <div key={d} className="contents">
              <span className="text-xs viz-tinta-2">{DIAS[d]}</span>
              {fila.map((v, h) => (
                <div
                  key={h}
                  className="h-5 rounded-[3px]"
                  style={{ background: paso(v) ? `var(--seq-${paso(v)})` : 'var(--viz-pista)' }}
                  title={`${DIAS[d]} ${h}:00 — ${num(v)} mensaje${v === 1 ? '' : 's'}`}
                />
              ))}
            </div>
          ))}
          <span />
          {Array.from({ length: 24 }, (_, h) => (
            <span key={h} className="text-[10px] viz-tinta-2 text-center">{h % 3 === 0 ? h : ''}</span>
          ))}
        </div>
        <div className="flex items-center gap-1 justify-end mt-2 text-[10px] viz-tinta-2">
          <span>menos</span>
          {[1, 2, 3, 4, 5, 6].map((i) => (
            <span key={i} className="w-4 h-3 rounded-[2px]" style={{ background: `var(--seq-${i})` }} />
          ))}
          <span>más</span>
        </div>
      </div>
    </div>
  );
}

export function BarrasPorDia({ dias }: { dias: { fecha: string; entrantes: number; nuevas: number }[] }) {
  const max = Math.max(1, ...dias.map((d) => d.entrantes));
  return (
    <div className="flex items-end gap-2 h-36">
      {dias.map((d, i) => (
        <div key={d.fecha} className="flex-1 flex flex-col items-center justify-end h-full"
          title={`${DIAS[i]}: ${num(d.entrantes)} mensajes · ${num(d.nuevas)} contactos nuevos`}>
          <span className="text-xs viz-tinta mb-1">{d.entrantes || ''}</span>
          <div
            className="w-full max-w-[40px] rounded-t"
            style={{ height: `${(d.entrantes / max) * 100}%`, minHeight: d.entrantes ? 4 : 0, background: 'var(--seq-5)' }}
          />
          <span className="text-xs viz-tinta-2 mt-1">{DIAS[i]}</span>
        </div>
      ))}
    </div>
  );
}

export function Asignacion({ filas }: { filas: { nombre: string; conversaciones: number }[] }) {
  const total = Math.max(1, filas.reduce((s, f) => s + f.conversaciones, 0));
  return (
    <div>
      <div className="flex gap-3 text-xs viz-tinta-2 mb-3">
        <span className="flex items-center gap-1"><span className="w-3 h-3 rounded-sm" style={{ background: 'var(--serie-bot)' }} />Bot</span>
        <span className="flex items-center gap-1"><span className="w-3 h-3 rounded-sm" style={{ background: 'var(--serie-asesora)' }} />Asesora</span>
      </div>
      <ul className="space-y-2">
        {filas.map((f) => {
          const pct = Math.round((100 * f.conversaciones) / total);
          const bot = f.nombre === 'bot';
          return (
            <li key={f.nombre} className="grid grid-cols-[84px_1fr_56px] items-center gap-2 text-sm" title={`${bot ? 'Bot' : f.nombre}: ${num(f.conversaciones)} (${pct}%)`}>
              <span className="viz-tinta truncate">{bot ? '🤖 Bot' : f.nombre}</span>
              <div className="h-3 rounded viz-pista">
                <div className="h-3 rounded" style={{ width: `${pct}%`, minWidth: 4, background: bot ? 'var(--serie-bot)' : 'var(--serie-asesora)' }} />
              </div>
              <span className="text-right viz-tinta">{num(f.conversaciones)} <span className="viz-tinta-2 text-xs">{pct}%</span></span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
