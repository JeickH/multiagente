import { useRouter } from 'next/router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Layout from '../components/Layout';
import { authedFetch } from '../lib/api';
import { fechaHoraCorta } from '../lib/fechas';

/**
 * TikTok — publicar videos en la cuenta de TikTok de Gloma.
 *
 * Panel interno: SOLO la cuenta de Gloma. Antes de pedir nada se pregunta a
 * `/tiktok/access`; si la respuesta es no, se muestra «no disponible» y no se
 * llama a ningún otro endpoint. El backend igual responde 403 a cualquier
 * otra cuenta.
 *
 * Sigue las pautas de Direct Post de TikTok (content-sharing-guidelines):
 *   - se muestra la cuenta (avatar + nombre) que va a recibir el video,
 *     leída de creator_info cada vez que se abre la pantalla;
 *   - privacidad SIN valor por defecto y solo con las opciones de la cuenta;
 *   - comentarios / dúo / stitch sin marcar, y en gris si la cuenta los
 *     tiene apagados;
 *   - divulgación de contenido comercial apagada por defecto, con «Tu marca»
 *     y «Contenido de marca» y sus avisos de etiqueta;
 *   - el contenido de marca no puede ser «Solo yo»;
 *   - declaración de la Music Usage Confirmation (y de la Branded Content
 *     Policy cuando aplica) junto al botón;
 *   - vista previa, validación de la duración máxima, y nada se manda a
 *     TikTok hasta que la persona pulsa Publicar;
 *   - estado del proceso y aviso de que puede tardar en aparecer.
 *
 * El video sube del navegador a S3 con un POST prefirmado (no cabe por
 * Amplify ni por API Gateway) y el backend lo manda a TikTok por partes.
 */

type Creador = {
  nickname: string | null;
  username: string | null;
  avatar_url: string | null;
  privacy_level_options: string[];
  comment_disabled: boolean;
  duet_disabled: boolean;
  stitch_disabled: boolean;
  max_video_post_duration_sec: number | null;
};

type Cuenta = {
  conectada: boolean;
  display_name: string | null;
  avatar_url: string | null;
  conectada_at: string | null;
  creador: Creador | null;
  aviso: string | null;
};

type Publicacion = {
  id: number;
  modo: 'directo' | 'borrador';
  estado: 'subiendo' | 'procesando' | 'publicado' | 'en_borradores' | 'fallido';
  titulo: string | null;
  privacy_level: string | null;
  error: string | null;
  post_id: string | null;
  created_at: string;
  updated_at: string;
};

const PRIVACIDAD: Record<string, string> = {
  PUBLIC_TO_EVERYONE: 'Todos',
  MUTUAL_FOLLOW_FRIENDS: 'Amigos (seguidores mutuos)',
  FOLLOWER_OF_CREATOR: 'Seguidores',
  SELF_ONLY: 'Solo yo',
};

const ESTADO: Record<Publicacion['estado'], { texto: string; clase: string }> = {
  subiendo: { texto: 'Enviando a TikTok…', clase: 'bg-blue-50 text-blue-800 border-blue-200' },
  procesando: { texto: 'TikTok lo está procesando…', clase: 'bg-yellow-50 text-amber-800 border-amber-200' },
  publicado: { texto: 'Publicado', clase: 'bg-green-50 text-green-700 border-gloma-rose' },
  en_borradores: { texto: 'En borradores de TikTok', clase: 'bg-green-50 text-green-700 border-gloma-rose' },
  fallido: { texto: 'No se publicó', clase: 'bg-red-50 text-red-700 border-red-200' },
};

const TIPOS = ['video/mp4', 'video/quicktime', 'video/webm'];
const MAX_MB = 500;
const TITULO_MAX = 2200;
const MUSICA = 'https://www.tiktok.com/legal/page/global/music-usage-confirmation/en';
const MARCA = 'https://www.tiktok.com/legal/page/global/bc-policy/en';

/** Largo como lo cuenta TikTok: unidades UTF-16 (un emoji vale 2). */
const largoUtf16 = (s: string) => s.length;

const terminal = (e: Publicacion['estado']) => e === 'publicado' || e === 'en_borradores' || e === 'fallido';


/** Sube el archivo a S3 con el POST prefirmado, reportando el avance. */
function subirAS3(url: string, campos: Record<string, string>, archivo: File, avance: (p: number) => void) {
  return new Promise<void>((resolve, reject) => {
    const form = new FormData();
    Object.entries(campos).forEach(([k, v]) => form.append(k, v));
    form.append('file', archivo); // el archivo va al final: S3 ignora lo que venga después
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.upload.onprogress = (e) => e.lengthComputable && avance(Math.round((e.loaded / e.total) * 100));
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300 ? resolve() : reject(new Error('No se pudo subir el video.')));
    xhr.onerror = () => reject(new Error('No se pudo subir el video. Revisa tu conexión.'));
    xhr.send(form);
  });
}

function Casilla({
  checked, onChange, disabled, children, ayuda, title,
}: {
  checked: boolean; onChange: (v: boolean) => void; disabled?: boolean;
  children: React.ReactNode; ayuda?: string; title?: string;
}) {
  return (
    <label className={`flex items-start gap-2 text-sm ${disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}`} title={title}>
      <input
        type="checkbox" className="mt-0.5 accent-gloma-brown" checked={checked} disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span>
        <span className="text-gloma-brown">{children}</span>
        {ayuda && <span className="block text-xs text-gloma-brown-light">{ayuda}</span>}
      </span>
    </label>
  );
}

export default function TikTokPage() {
  const router = useRouter();
  const [acceso, setAcceso] = useState<boolean | null>(null);
  // Conectar, desconectar y publicar: solo el owner de la cuenta de Gloma.
  const [puedePublicar, setPuedePublicar] = useState(false);
  const [cuenta, setCuenta] = useState<Cuenta | null>(null);
  const [historial, setHistorial] = useState<Publicacion[]>([]);
  const [cargando, setCargando] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [ocupado, setOcupado] = useState(false);

  // Formulario
  const [modo, setModo] = useState<'directo' | 'borrador'>('directo');
  const [archivo, setArchivo] = useState<File | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [duracion, setDuracion] = useState<number | null>(null);
  const [titulo, setTitulo] = useState('');
  const [privacidad, setPrivacidad] = useState('');
  const [comentarios, setComentarios] = useState(false);
  const [duo, setDuo] = useState(false);
  const [stitch, setStitch] = useState(false);
  const [comercial, setComercial] = useState(false);
  const [marcaPropia, setMarcaPropia] = useState(false);
  const [deMarca, setDeMarca] = useState(false);

  // Proceso
  const [avance, setAvance] = useState<number | null>(null);
  const [actual, setActual] = useState<Publicacion | null>(null);
  const sondeo = useRef<number | null>(null);

  const cargar = useCallback(async () => {
    setCargando(true);
    setError(null);
    try {
      const a = await authedFetch<{ allowed: boolean; puede_publicar: boolean }>('/tiktok/access');
      setAcceso(a.allowed);
      setPuedePublicar(a.puede_publicar);
      if (!a.allowed) return; // otra cuenta: no se llama a nada más
      const [c, h] = await Promise.all([
        authedFetch<Cuenta>('/tiktok/cuenta'),
        authedFetch<Publicacion[]>('/tiktok/publicaciones'),
      ]);
      setCuenta(c);
      setHistorial(h);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo cargar TikTok.');
    } finally {
      setCargando(false);
    }
  }, []);

  useEffect(() => {
    cargar();
    return () => {
      if (sondeo.current) window.clearInterval(sondeo.current);
    };
  }, [cargar]);

  useEffect(() => () => {
    if (preview) URL.revokeObjectURL(preview);
  }, [preview]);

  const creador = cuenta?.creador ?? null;
  const maxDur = creador?.max_video_post_duration_sec ?? null;
  const largaDemas = duracion !== null && maxDur !== null && duracion > maxDur + 0.5;

  // Contenido de marca no puede ser privado: si se marca, se sale de «Solo yo».
  useEffect(() => {
    if (deMarca && privacidad === 'SELF_ONLY') setPrivacidad('');
  }, [deMarca, privacidad]);

  const faltaComercial = comercial && !marcaPropia && !deMarca;
  const enCurso = ocupado || (actual !== null && !terminal(actual.estado));

  const motivoBloqueo = useMemo(() => {
    if (!creador) return 'La cuenta de TikTok no está lista.';
    if (!archivo) return 'Elige un video.';
    if (largaDemas) return `El video dura más de ${maxDur} s, el máximo de esta cuenta.`;
    if (modo === 'directo') {
      if (!privacidad) return 'Elige quién puede ver el video.';
      if (faltaComercial) return 'Indica si tu contenido promociona tu propia marca, a un tercero o ambos.';
      if (largoUtf16(titulo) > TITULO_MAX) return 'El texto supera los 2.200 caracteres.';
    }
    return null;
  }, [creador, archivo, largaDemas, maxDur, modo, privacidad, faltaComercial, titulo]);

  function elegirArchivo(f: File | null) {
    setError(null);
    setDuracion(null);
    if (preview) URL.revokeObjectURL(preview);
    setPreview(null);
    setArchivo(null);
    if (!f) return;
    if (!TIPOS.includes(f.type)) {
      setError('El video debe ser MP4, MOV o WebM.');
      return;
    }
    if (f.size > MAX_MB * 1024 * 1024) {
      setError(`El video debe pesar como máximo ${MAX_MB} MB.`);
      return;
    }
    setArchivo(f);
    setPreview(URL.createObjectURL(f));
  }

  async function conectar() {
    setOcupado(true);
    setError(null);
    try {
      const { url } = await authedFetch<{ url: string }>('/tiktok/connect');
      window.location.href = url;
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo iniciar la conexión.');
      setOcupado(false);
    }
  }

  async function desconectar() {
    if (!window.confirm('¿Desconectar la cuenta de TikTok? Se revoca el acceso y se borran los tokens.')) return;
    setOcupado(true);
    try {
      await authedFetch('/tiktok/cuenta', { method: 'DELETE' });
      await cargar();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo desconectar.');
    } finally {
      setOcupado(false);
    }
  }

  function seguir(pub: Publicacion) {
    setActual(pub);
    if (sondeo.current) window.clearInterval(sondeo.current);
    sondeo.current = window.setInterval(async () => {
      try {
        const p = await authedFetch<Publicacion>(`/tiktok/publicaciones/${pub.id}`);
        setActual(p);
        if (terminal(p.estado)) {
          if (sondeo.current) window.clearInterval(sondeo.current);
          sondeo.current = null;
          authedFetch<Publicacion[]>('/tiktok/publicaciones').then(setHistorial).catch(() => {});
        }
      } catch {
        /* se reintenta en el siguiente ciclo */
      }
    }, 4000);
  }

  async function publicar() {
    if (!archivo || motivoBloqueo) return;
    setOcupado(true);
    setError(null);
    setActual(null);
    try {
      const subida = await authedFetch<{ url: string; campos: Record<string, string>; referencia: string }>(
        '/tiktok/video/preparar',
        { method: 'POST', body: JSON.stringify({ tamano: archivo.size, tipo: archivo.type }) },
      );
      setAvance(0);
      await subirAS3(subida.url, subida.campos, archivo, setAvance);
      const pub = await authedFetch<Publicacion>('/tiktok/publicar', {
        method: 'POST',
        body: JSON.stringify({
          referencia: subida.referencia,
          modo,
          titulo: modo === 'directo' ? titulo : '',
          privacy_level: modo === 'directo' ? privacidad : null,
          permitir_comentarios: comentarios,
          permitir_duo: duo,
          permitir_stitch: stitch,
          marca_propia: comercial && marcaPropia,
          contenido_de_marca: comercial && deMarca,
          duracion_seg: duracion,
        }),
      });
      seguir(pub);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo publicar.');
    } finally {
      setAvance(null);
      setOcupado(false);
    }
  }

  function otroVideo() {
    elegirArchivo(null);
    setActual(null);
    setTitulo('');
    setPrivacidad('');
    setComentarios(false);
    setDuo(false);
    setStitch(false);
    setComercial(false);
    setMarcaPropia(false);
    setDeMarca(false);
  }

  // ── pantallas ──────────────────────────────────────────────────────────────

  if (acceso === false) {
    return (
      <Layout variant="fullscreen">
        <div className="flex-1 p-8 font-body">
          <h1 className="text-3xl font-heading font-bold text-gloma-brown">TikTok</h1>
          <p className="text-sm text-gloma-brown-light mt-2">Esta ventana no está disponible para tu cuenta.</p>
        </div>
      </Layout>
    );
  }

  const declaracion = comercial && deMarca ? (
    <>
      Al publicar, aceptas la{' '}
      <a href={MARCA} target="_blank" rel="noreferrer" className="underline">Branded Content Policy</a> y la{' '}
      <a href={MUSICA} target="_blank" rel="noreferrer" className="underline">Music Usage Confirmation</a> de TikTok.
    </>
  ) : (
    <>
      Al publicar, aceptas la{' '}
      <a href={MUSICA} target="_blank" rel="noreferrer" className="underline">Music Usage Confirmation</a> de TikTok.
    </>
  );

  return (
    <Layout variant="fullscreen">
      <div className="flex-1 overflow-auto p-8 font-body">
        <header className="mb-6 flex items-start justify-between gap-4 flex-wrap">
          <div>
            <h1 className="text-3xl font-heading font-bold text-gloma-brown">TikTok</h1>
            <p className="text-sm text-gloma-brown-light mt-1">Publica videos en la cuenta de TikTok de Gloma.</p>
          </div>
          {cuenta?.conectada && puedePublicar && (
            <button
              type="button" onClick={desconectar} disabled={ocupado || enCurso}
              className="text-sm px-4 py-2 rounded-lg border border-gloma-rose text-gloma-brown hover:bg-gloma-cream disabled:opacity-50"
            >
              Desconectar
            </button>
          )}
        </header>

        {router.query.conectada === '1' && cuenta?.conectada && (
          <p className="mb-4 text-sm rounded-lg border border-gloma-rose bg-green-50 text-green-700 px-4 py-2" role="status">
            Cuenta de TikTok conectada.
          </p>
        )}
        {error && (
          <p className="mb-4 text-sm rounded-lg border border-red-200 bg-red-50 text-red-700 px-4 py-2" role="alert">{error}</p>
        )}

        {!cargando && !puedePublicar && (
          <p className="mb-4 text-sm rounded-lg border border-amber-200 bg-yellow-50 text-amber-800 px-4 py-2">
            Solo la administradora de la cuenta de Gloma puede conectar TikTok y publicar videos. Aquí puedes ver la
            cuenta conectada y los últimos envíos.
          </p>
        )}

        {cargando && !cuenta ? (
          <p className="text-sm text-gloma-brown-light">Cargando…</p>
        ) : !cuenta?.conectada ? (
          <section className="bg-white border border-gloma-rose rounded-xl p-6 max-w-xl">
            <h2 className="font-heading font-bold text-gloma-brown text-lg">Conecta la cuenta de TikTok</h2>
            <p className="text-sm text-gloma-brown-light mt-2">
              Te llevamos a TikTok para que inicies sesión y autorices a Gloma a ver el nombre y la foto de la cuenta
              y a publicar los videos que tú elijas. Puedes desconectarla cuando quieras.
            </p>
            <button
              type="button" onClick={conectar} disabled={ocupado || !puedePublicar}
              className="mt-4 text-sm px-4 py-2 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark disabled:opacity-50"
            >
              Conectar TikTok
            </button>
          </section>
        ) : (
          <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_minmax(0,22rem)] max-w-6xl">
            <section className="bg-white border border-gloma-rose rounded-xl p-6 space-y-5">
              {/* Cuenta que recibe el video */}
              <div className="flex items-center gap-3">
                {(creador?.avatar_url || cuenta.avatar_url) && (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    src={creador?.avatar_url || cuenta.avatar_url || ''} alt=""
                    className="w-12 h-12 rounded-full border border-gloma-rose object-cover"
                    referrerPolicy="no-referrer"
                  />
                )}
                <div>
                  <p className="text-xs text-gloma-brown-light">Se publica en</p>
                  <p className="font-heading font-bold text-gloma-brown">
                    {creador?.nickname || cuenta.display_name || 'Cuenta de TikTok'}
                    {creador?.username && (
                      <span className="font-body font-normal text-sm text-gloma-brown-light"> @{creador.username}</span>
                    )}
                  </p>
                </div>
              </div>

              {cuenta.aviso && (
                <div className="text-sm rounded-lg border border-amber-200 bg-yellow-50 text-amber-800 px-4 py-3">
                  {cuenta.aviso}{' '}
                  {puedePublicar && (
                    <button type="button" onClick={conectar} className="underline">Volver a conectar</button>
                  )}
                </div>
              )}

              {!puedePublicar ? null : actual ? (
                <div className="space-y-3">
                  <p className={`text-sm rounded-lg border px-4 py-3 ${ESTADO[actual.estado].clase}`} role="status">
                    <strong>{ESTADO[actual.estado].texto}</strong>
                    {actual.estado === 'fallido' && actual.error ? ` — ${actual.error}` : ''}
                  </p>
                  {!terminal(actual.estado) && (
                    <p className="text-xs text-gloma-brown-light">
                      Puedes quedarte en esta pantalla: el estado se actualiza solo.
                    </p>
                  )}
                  {actual.estado === 'publicado' && (
                    <p className="text-sm text-gloma-brown-light">
                      TikTok puede tardar unos minutos en procesar el video y mostrarlo en el perfil.
                      {actual.privacy_level === 'SELF_ONLY' && ' Quedó como «Solo yo»: solo lo ve la cuenta.'}
                    </p>
                  )}
                  {actual.estado === 'en_borradores' && (
                    <p className="text-sm text-gloma-brown-light">
                      Abre la app de TikTok: en las notificaciones está el video para terminar de editarlo y publicarlo.
                    </p>
                  )}
                  {terminal(actual.estado) && (
                    <button
                      type="button" onClick={otroVideo}
                      className="text-sm px-4 py-2 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark"
                    >
                      Publicar otro video
                    </button>
                  )}
                </div>
              ) : (
                <>
                  {/* Modo */}
                  <fieldset className="flex flex-wrap gap-4 text-sm text-gloma-brown">
                    <legend className="sr-only">Cómo enviarlo</legend>
                    <label className="flex items-center gap-2 cursor-pointer">
                      <input type="radio" name="modo" className="accent-gloma-brown" checked={modo === 'directo'}
                        onChange={() => setModo('directo')} />
                      Publicar directo
                    </label>
                    <label className="flex items-center gap-2 cursor-pointer">
                      <input type="radio" name="modo" className="accent-gloma-brown" checked={modo === 'borrador'}
                        onChange={() => setModo('borrador')} />
                      Enviar a borradores de TikTok
                    </label>
                  </fieldset>

                  {/* Video y vista previa */}
                  <div>
                    <label className="block text-sm font-medium text-gloma-brown mb-1" htmlFor="video">Video</label>
                    <input
                      id="video" type="file" accept={TIPOS.join(',')} disabled={enCurso}
                      onChange={(e) => elegirArchivo(e.target.files?.[0] ?? null)}
                      className="block text-sm text-gloma-brown-light"
                    />
                    <p className="text-xs text-gloma-brown-light mt-1">
                      MP4, MOV o WebM, hasta {MAX_MB} MB{maxDur ? ` y ${maxDur} s` : ''}.
                    </p>
                    {preview && (
                      <video
                        src={preview} controls playsInline
                        onLoadedMetadata={(e) => setDuracion(e.currentTarget.duration)}
                        className="mt-3 max-h-96 rounded-lg border border-gloma-rose bg-black"
                      />
                    )}
                    {duracion !== null && (
                      <p className={`text-xs mt-1 ${largaDemas ? 'text-red-700' : 'text-gloma-brown-light'}`}>
                        Dura {Math.round(duracion)} s{largaDemas ? ` — el máximo de esta cuenta es ${maxDur} s.` : '.'}
                      </p>
                    )}
                  </div>

                  {modo === 'borrador' ? (
                    <p className="text-sm text-gloma-brown-light">
                      El video llega a la bandeja de TikTok de la cuenta. El texto, la privacidad y las demás opciones
                      se eligen allá, en la app de TikTok, antes de publicarlo.
                    </p>
                  ) : (
                    <>
                      {/* Texto */}
                      <div>
                        <label className="block text-sm font-medium text-gloma-brown mb-1" htmlFor="titulo">Texto</label>
                        <textarea
                          id="titulo" rows={3} value={titulo} onChange={(e) => setTitulo(e.target.value)}
                          placeholder="Escribe el texto del video, con #hashtags si quieres"
                          className="w-full border border-gloma-rose rounded-lg px-3 py-2 text-sm"
                        />
                        <p className={`text-xs text-right ${largoUtf16(titulo) > TITULO_MAX ? 'text-red-700' : 'text-gloma-brown-light'}`}>
                          {largoUtf16(titulo)} / {TITULO_MAX}
                        </p>
                      </div>

                      {/* Privacidad: sin valor por defecto */}
                      <div>
                        <label className="block text-sm font-medium text-gloma-brown mb-1" htmlFor="privacidad">
                          Quién puede ver este video
                        </label>
                        <select
                          id="privacidad" value={privacidad} onChange={(e) => setPrivacidad(e.target.value)}
                          className="w-full border border-gloma-rose rounded-lg px-3 py-2 text-sm bg-white"
                        >
                          <option value="" disabled>Elige una opción</option>
                          {(creador?.privacy_level_options ?? []).map((p) => {
                            const bloqueada = p === 'SELF_ONLY' && comercial && deMarca;
                            return (
                              <option key={p} value={p} disabled={bloqueada}
                                title={bloqueada ? 'El contenido de marca no puede ser privado.' : undefined}>
                                {PRIVACIDAD[p] ?? p}{bloqueada ? ' (no disponible con contenido de marca)' : ''}
                              </option>
                            );
                          })}
                        </select>
                      </div>

                      {/* Interacciones: sin marcar por defecto */}
                      <fieldset className="space-y-2">
                        <legend className="text-sm font-medium text-gloma-brown mb-1">Permitir a los usuarios</legend>
                        <Casilla checked={comentarios && !creador?.comment_disabled} onChange={setComentarios}
                          disabled={creador?.comment_disabled}
                          ayuda={creador?.comment_disabled ? 'Desactivado en la configuración de la cuenta de TikTok.' : undefined}>
                          Comentar
                        </Casilla>
                        <Casilla checked={duo && !creador?.duet_disabled} onChange={setDuo}
                          disabled={creador?.duet_disabled}
                          ayuda={creador?.duet_disabled ? 'Desactivado en la configuración de la cuenta de TikTok.' : undefined}>
                          Hacer dúo
                        </Casilla>
                        <Casilla checked={stitch && !creador?.stitch_disabled} onChange={setStitch}
                          disabled={creador?.stitch_disabled}
                          ayuda={creador?.stitch_disabled ? 'Desactivado en la configuración de la cuenta de TikTok.' : undefined}>
                          Hacer stitch
                        </Casilla>
                      </fieldset>

                      {/* Divulgación de contenido comercial */}
                      <fieldset className="rounded-lg border border-gloma-rose p-4 space-y-3">
                        <label className="flex items-center justify-between gap-3 cursor-pointer">
                          <span>
                            <span className="block text-sm font-medium text-gloma-brown">Divulgar contenido comercial</span>
                            <span className="block text-xs text-gloma-brown-light">
                              Indica si este video promociona productos o servicios a cambio de algo de valor.
                            </span>
                          </span>
                          <input
                            type="checkbox" role="switch" aria-checked={comercial} checked={comercial}
                            onChange={(e) => {
                              setComercial(e.target.checked);
                              if (!e.target.checked) { setMarcaPropia(false); setDeMarca(false); }
                            }}
                            className="w-5 h-5 accent-gloma-brown"
                          />
                        </label>
                        {comercial && (
                          <div className="space-y-2 pl-1">
                            <Casilla checked={marcaPropia} onChange={setMarcaPropia}
                              ayuda="Promocionas tu propio negocio o marca.">
                              Tu marca
                            </Casilla>
                            <Casilla checked={deMarca} onChange={setDeMarca}
                              disabled={privacidad === 'SELF_ONLY'}
                              title={privacidad === 'SELF_ONLY' ? 'El contenido de marca no puede ser privado.' : undefined}
                              ayuda={privacidad === 'SELF_ONLY'
                                ? 'El contenido de marca no puede ser privado: cambia la privacidad para marcarlo.'
                                : 'Promocionas a otra marca o a un tercero (alianza pagada).'}>
                              Contenido de marca
                            </Casilla>
                            {faltaComercial && (
                              <p className="text-xs text-amber-800">
                                Indica si tu contenido te promociona a ti, a un tercero o a ambos.
                              </p>
                            )}
                            {(marcaPropia || deMarca) && (
                              <p className="text-xs text-gloma-brown-light">
                                {deMarca
                                  ? 'Tu video quedará etiquetado como «Colaboración pagada» (Paid partnership).'
                                  : 'Tu video quedará etiquetado como «Contenido promocional» (Promotional content).'}
                              </p>
                            )}
                          </div>
                        )}
                      </fieldset>
                    </>
                  )}

                  <p className="text-xs text-gloma-brown-light">{declaracion}</p>

                  <div className="flex items-center gap-3 flex-wrap">
                    <span title={motivoBloqueo ?? undefined}>
                      <button
                        type="button" onClick={publicar} disabled={!!motivoBloqueo || enCurso}
                        className="text-sm px-5 py-2 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark disabled:opacity-50"
                      >
                        {modo === 'directo' ? 'Publicar' : 'Enviar a borradores'}
                      </button>
                    </span>
                    {avance !== null && (
                      <span className="text-sm text-gloma-brown-light" role="status">Subiendo el video… {avance} %</span>
                    )}
                    {avance === null && ocupado && <span className="text-sm text-gloma-brown-light">Preparando…</span>}
                    {!ocupado && motivoBloqueo && archivo && (
                      <span className="text-xs text-gloma-brown-light">{motivoBloqueo}</span>
                    )}
                  </div>
                </>
              )}
            </section>

            <aside className="bg-white border border-gloma-rose rounded-xl p-5 h-fit">
              <h2 className="font-heading font-bold text-gloma-brown mb-3">Últimos envíos</h2>
              {historial.length === 0 ? (
                <p className="text-sm text-gloma-brown-light">Todavía no se ha enviado ningún video.</p>
              ) : (
                <ul className="space-y-3">
                  {historial.map((p) => (
                    <li key={p.id} className="text-sm border-b border-gray-100 pb-2 last:border-0">
                      <p className="text-gloma-brown truncate" title={p.titulo ?? ''}>
                        {p.titulo || (p.modo === 'borrador' ? 'Borrador' : 'Sin texto')}
                      </p>
                      <p className="text-xs text-gloma-brown-light">
                        {fechaHoraCorta(p.created_at)} · {ESTADO[p.estado].texto}
                        {p.privacy_level ? ` · ${PRIVACIDAD[p.privacy_level] ?? p.privacy_level}` : ''}
                      </p>
                      {p.estado === 'fallido' && p.error && <p className="text-xs text-red-700">{p.error}</p>}
                    </li>
                  ))}
                </ul>
              )}
            </aside>
          </div>
        )}
      </div>
    </Layout>
  );
}
