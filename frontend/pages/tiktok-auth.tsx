import Link from 'next/link';
import { useRouter } from 'next/router';
import { useEffect, useRef, useState } from 'react';
import { authedFetch } from '../lib/api';

/**
 * Regreso del login de TikTok (redirect URI registrada:
 * `https://glomacx.com/tiktok-auth/`, exacta y con barra final).
 *
 * TikTok vuelve al dominio de la landing, pero la sesión vive en
 * `app.glomacx.com` (localStorage es por origen). Por eso esta página hace
 * dos cosas según dónde cargue:
 *
 *   glomacx.com / www  → reenvía `code` y `state` tal cual a app.glomacx.com
 *                        (misma ruta). No lee ni guarda nada.
 *   app.glomacx.com    → borra el code de la barra de direcciones, confirma
 *                        que la sesión es de la cuenta de Gloma y manda
 *                        code + state al backend, que valida el state (un
 *                        solo uso, de este usuario) y cambia el code.
 *
 * No va en PUBLIC_PAGES: en el host de la app exige sesión como cualquier
 * pantalla privada. En la landing el guard ya la deja pasar (host público).
 */

const HOST_APP: Record<string, string> = {
  'glomacx.com': 'app.glomacx.com',
  'www.glomacx.com': 'app.glomacx.com',
};

type Fase = 'trabajando' | 'no-disponible' | 'error';

export default function TikTokAuth() {
  const router = useRouter();
  const yaCorrio = useRef(false);
  const [fase, setFase] = useState<Fase>('trabajando');
  const [mensaje, setMensaje] = useState('Conectando tu cuenta de TikTok…');

  useEffect(() => {
    if (yaCorrio.current) return; // StrictMode monta dos veces: un code sirve una vez
    yaCorrio.current = true;

    const destino = HOST_APP[window.location.hostname.toLowerCase()];
    if (destino) {
      window.location.replace(`https://${destino}/tiktok-auth/${window.location.search}`);
      return;
    }

    const params = new URLSearchParams(window.location.search);
    const code = params.get('code');
    const state = params.get('state');
    const error = params.get('error');
    // El code no se queda en el historial ni en la barra.
    window.history.replaceState(null, '', window.location.pathname);

    (async () => {
      try {
        const acceso = await authedFetch<{ allowed: boolean }>('/tiktok/access');
        if (!acceso.allowed) {
          setFase('no-disponible');
          return;
        }
        if (error) {
          setFase('error');
          setMensaje('No se completó la conexión en TikTok. Puedes intentarlo de nuevo.');
          return;
        }
        if (!code || !state) {
          setFase('error');
          setMensaje('TikTok no devolvió la autorización. Vuelve a conectar la cuenta.');
          return;
        }
        await authedFetch('/tiktok/callback', {
          method: 'POST',
          body: JSON.stringify({ code, state }),
        });
        router.replace('/tiktok?conectada=1');
      } catch (e) {
        setFase('error');
        setMensaje(e instanceof Error ? e.message : 'No se pudo conectar la cuenta de TikTok.');
      }
    })();
  }, [router]);

  return (
    <main className="min-h-screen flex items-center justify-center bg-gloma-cream font-body p-6">
      <div className="bg-white border border-gloma-rose rounded-2xl p-8 max-w-md w-full text-center">
        <h1 className="font-heading font-bold text-2xl text-gloma-brown mb-3">TikTok</h1>
        {fase === 'no-disponible' ? (
          <p className="text-sm text-gloma-brown-light">Esta ventana no está disponible para tu cuenta.</p>
        ) : (
          <p className={`text-sm ${fase === 'error' ? 'text-red-700' : 'text-gloma-brown-light'}`} role="status">
            {mensaje}
          </p>
        )}
        {fase !== 'trabajando' && (
          <Link
            href={fase === 'no-disponible' ? '/' : '/tiktok'}
            className="inline-block mt-6 text-sm px-4 py-2 rounded-lg bg-gloma-brown text-white hover:bg-gloma-brown-dark"
          >
            {fase === 'no-disponible' ? 'Volver al inicio' : 'Volver a TikTok'}
          </Link>
        )}
      </div>
    </main>
  );
}
